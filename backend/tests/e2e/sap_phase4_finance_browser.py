"""Playwright run of the SAP Phase 4 FINANCE & ACCOUNTS journeys in real Chromium. Do not run this directly:
`python -m tests.e2e.run_sap_phase2_browser --finance` creates a DISPOSABLE database, seeds dedicated `ZZTEST` identities (one Finance account, three
students, one SAP Administrator), starts a local backend (:8001, simulator gateway) and frontend (:3000) against it, runs this script and tears everything
down. All payment / refund data is created through the running stack's own API (the simulator gateway lives in that process). Prints PASS/FAIL per check."""
import json, os, sys, traceback, uuid
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import httpx
from playwright.sync_api import sync_playwright, expect

D = json.load(open(os.environ["SAP_E2E_CONFIG"]))
FE, BE = os.environ.get("SAP_E2E_FRONTEND", "http://localhost:3000"), os.environ.get("SAP_E2E_BACKEND", "http://localhost:8001/api/v1")
for _u in (FE, BE):
    assert _u.startswith(("http://localhost", "http://127.0.0.1")), f"refusing to drive a non-local server: {_u}"
RES = []


def check(name, cond, detail=""):
    RES.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  -> {detail}"), flush=True)


def api(method, path, tok=None, **kw):
    h = {"Authorization": f"Bearer {tok}"} if tok else {}
    return httpx.request(method, BE + path, headers={**h, **kw.pop("headers", {})}, timeout=60, **kw)


def login_api(portal, email):
    r = api("POST", f"/sap/auth/{portal}/login", json={"email": email, "password": D["pw"]})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def paid_rejected(admin_tok, key):
    """Through the running stack: the student pays online (simulator success), the admin confirms and rejects the admission. Returns (payment id, admission id)."""
    s = D["students"][key]
    st = login_api("student", s["email"])
    r = api("POST", f"/sap/student/obligations/{s['obligation']}/payments/online", st, headers={"Idempotency-Key": uuid.uuid4().hex})
    assert r.status_code == 201, r.text
    pay = r.json()
    o = api("POST", f"/sap/student/dev/simulator/{pay['ref']}/outcome", st, json={"outcome": "success"})
    assert o.status_code == 200 and "verified" in o.json()["delivered"], o.text
    assert api("POST", f"/sap/admin/payments/{pay['id']}/confirm", admin_tok, json={}).status_code == 200
    assert api("POST", f"/sap/admin/admissions/{s['admission']}/reject", admin_tok, json={"remark": "ZZTEST browser: rejected"}).status_code == 200
    return pay["id"], s["admission"]


def finance_login(page):
    page.goto(f"{FE}/sap/finance/login")
    page.fill("#sap-email", D["finance"]); page.fill("#sap-password", D["pw"]); page.click("button[type=submit]")
    page.wait_for_url(f"{FE}/sap/finance", timeout=30000)
    page.wait_for_selector("text=Sign out", timeout=20000)


def dialog_click(page, name):
    page.get_by_role("dialog").last.get_by_role("button", name=name, exact=True).click()


def run():
    admin_tok = login_api("admin", D["admin"])
    # ── seed through the running stack ───────────────────────────────────────────────────────────────────────────
    pay_a, adm_a = paid_rejected(admin_tok, "e4a")
    r = api("POST", f"/sap/admin/payments/{pay_a}/refund-decision", admin_tok, json={"decision": "eligible", "remark": "ZZTEST browser: rejected admission, refund in full"})
    assert r.status_code == 201, r.text
    refund_id = r.json()["refund"]["id"]
    pay_b, adm_b = paid_rejected(admin_tok, "e4b")
    r = api("POST", "/sap/admin/finance-requests", admin_tok, json={"kind": "reopen_clearance", "admission_id": adm_b, "remark": "ZZTEST browser: reopen, paid admission"})
    assert r.status_code == 201, r.text
    req_clear = r.json()["id"]
    sc = D["students"]["e4c"]
    st = login_api("student", sc["email"])
    r = api("POST", f"/sap/student/obligations/{sc['obligation']}/payments/online", st, headers={"Idempotency-Key": uuid.uuid4().hex})
    assert r.status_code == 201, r.text
    pay_c = r.json()["id"]
    r = api("POST", "/sap/admin/finance-requests", admin_tok, json={"kind": "expiry_confirmation", "payment_id": pay_c, "remark": "ZZTEST browser: stuck at the gateway"})
    assert r.status_code == 201, r.text
    req_expiry = r.json()["id"]

    with sync_playwright() as p:
        br = p.chromium.launch()
        ctx = br.new_context()
        page = ctx.new_page()
        errs = []
        page.on("pageerror", lambda e: errs.append(str(e)))

        # 1. login and session establishment
        finance_login(page)
        keys = page.evaluate("Object.keys(localStorage)")
        check("finance portal signs in; only sap-finance-auth is stored", "sap-finance-auth" in keys and not {"ams-auth", "sap-admin-auth", "sap-student-auth"} & set(keys), keys)
        tok = json.loads(page.evaluate("localStorage.getItem('sap-finance-auth')"))["state"]["access_token"]
        me = api("GET", "/sap/auth/me", tok).json()
        check("the session is a Finance session (portal 'finance', no student roll)", me.get("portal") == "finance" and not me.get("student_roll"), me)

        # 2. dashboard
        page.wait_for_selector("text=Requests awaiting your decision", timeout=20000)
        body = page.inner_text("body")
        check("dashboard loads: 2 requests awaiting a decision, 1 refund awaiting initiation", "Requests awaiting your decision" in body and "Refunds awaiting initiation" in body, body[:300])
        check("dashboard shows the counts", page.locator("p.text-3xl").all_inner_texts()[:2] == ["2", "1"], page.locator("p.text-3xl").all_inner_texts())
        check("finance navigation has Requests, Refunds and Payments only", [n for n in ("Requests", "Refunds", "Payments") if page.get_by_role("link", name=n, exact=True).count() >= 1] == ["Requests", "Refunds", "Payments"]
              and page.get_by_role("link", name="Admissions", exact=True).count() == 0 and page.get_by_role("link", name="Clearance", exact=True).count() == 0)

        # 3. request list and detail with the decision-relevant context
        page.goto(f"{FE}/sap/finance/requests"); page.wait_for_selector("text=Reopening clearance", timeout=20000)
        rows = page.locator("tbody tr")
        check("request list shows both pending requests", rows.count() == 2 and page.get_by_text("Manual expiry confirmation").count() >= 1, rows.count())
        page.locator("tr", has_text="Reopening clearance").get_by_role("button", name="Review").click()
        page.wait_for_selector("text=Payment history", timeout=20000)
        dlg = page.get_by_role("dialog").last.inner_text()
        s = D["students"]["e4b"]
        check("detail shows the student, programme, batch and target term", s["name"] in dlg and s["programme"] in dlg and s["batch"] in dlg, dlg[:400])
        check("detail shows admission status, rejection remark and clearance status", "rejected" in dlg.lower() and "ZZTEST browser: rejected" in dlg and "clearance: approved" in dlg, dlg[:600])
        check("detail shows the SAP Administrator's request remark", "ZZTEST browser: reopen, paid admission" in dlg)
        check("detail shows fee lines, payment history, gateway verification and refunds", all(t in dlg for t in ("Fee lines", "Payment history", "Gateway verification", "Refunds")), dlg[:800])
        check("detail offers no clearance file or evidence download", page.get_by_role("dialog").last.get_by_role("link").count() == 0 and "download" not in dlg.lower())
        # 5 (approve)
        page.get_by_role("dialog").last.locator("textarea").fill("ZZTEST browser: reviewed and cleared")
        dialog_click(page, "Approve")
        page.wait_for_selector("text=Approved.", timeout=15000)
        check("approving a request is recorded server-side with Finance as decider", api("GET", f"/sap/finance/requests/{req_clear}", tok).json()["status"] == "approved")
        # reject the expiry confirmation
        page.locator("tr", has_text="Manual expiry confirmation").get_by_role("button", name="Review").click()
        page.wait_for_selector("text=Payment history", timeout=20000)
        dialog_click(page, "Reject")
        page.wait_for_selector("text=Rejected.", timeout=15000)
        check("rejecting a request is recorded", api("GET", f"/sap/finance/requests/{req_expiry}", tok).json()["status"] == "rejected")
        check("the SAP Administrator can now reopen on the strength of the approval (one-time)",
              api("POST", f"/sap/admin/admissions/{adm_b}/reopen", admin_tok, json={"remark": "ZZTEST browser: reopened"}).status_code == 200
              and api("POST", f"/sap/admin/admissions/{adm_b}/reopen", admin_tok, json={"remark": "again"}).status_code == 409)
        check("a decided request cannot be decided again", api("POST", f"/sap/finance/requests/{req_clear}/decision", tok, json={"decision": "reject"}).status_code == 409)

        # 6. refund initiation: full refund only, no amount control
        page.goto(f"{FE}/sap/finance/refunds"); page.wait_for_selector("text=Amount (full)", timeout=20000)
        page.locator("tbody tr").first.get_by_role("button", name="Open").click()
        page.wait_for_selector("text=Initiate full refund", timeout=15000)
        dlg = page.get_by_role("dialog").last
        check("refund dialog shows the full payment amount and has NO amount input", "the full payment" in dlg.inner_text() and dlg.locator("input").count() == 0 and dlg.locator("textarea").count() == 0
              and page.locator("input[type=number]").count() == 0, dlg.inner_text()[:300])
        dialog_click(page, "Initiate full refund")
        page.wait_for_selector("text=Refund submitted", timeout=30000)
        rf = api("GET", f"/sap/finance/refunds/{refund_id}", tok).json()
        check("the refund was made in full through the gateway and succeeded", rf["status"] == "succeeded" and rf["amount"] == rf["payment"]["amount"] and rf["merc_refund_ref_no"].startswith("SAPR-"), rf["status"])
        page.reload(); page.wait_for_selector("text=Succeeded", timeout=15000)
        check("the payment itself stays confirmed and the admission rejected after the refund",
              api("GET", f"/sap/finance/payments/{pay_a}", tok).json()["status"] == "confirmed" and api("GET", f"/sap/admin/admissions/{adm_a}", admin_tok).json()["status"] == "rejected")

        # 8. cross-portal and AMS route rejection
        page.goto(f"{FE}/sap/admin/payments"); page.wait_for_url(f"{FE}/sap/admin/login", timeout=20000)
        check("a Finance session cannot open an admin page (sent to the admin login)", "Sign out" not in page.inner_text("body"))
        page.goto(f"{FE}/sap/admission"); page.wait_for_url(f"{FE}/sap/login", timeout=20000)
        check("a Finance session cannot open a student page", True)
        check("Finance token: admin API 403, student API 403, AMS API 403, own API 200",
              api("GET", "/sap/admin/payments", tok).status_code == 403 and api("GET", "/sap/student/status", tok).status_code == 403
              and api("GET", "/auth/me", tok).status_code == 403 and api("GET", "/sap/finance/overview", tok).status_code == 200)
        check("admin token and student token cannot use Finance routes", api("GET", "/sap/finance/overview", admin_tok).status_code == 403 and api("GET", "/sap/finance/overview", st).status_code == 403)
        page.goto(f"{FE}/users"); page.wait_for_timeout(2500)
        ams_keys = page.evaluate("Object.keys(localStorage)")
        check("an AMS page is not usable with a Finance session (no AMS session, no data shown)", "ams-auth" not in ams_keys and "ZZTEST" not in page.inner_text("body"), page.url)
        ams = api("POST", "/auth/login", json={"email": D["finance"], "password": D["pw"]})
        check("the AMS login refuses the Finance account", ams.status_code == 403 and "Finance" in ams.text, ams.text[:150])

        # 7. logout and invalidation of the old session
        page.goto(f"{FE}/sap/finance"); page.wait_for_selector("text=Sign out", timeout=20000)
        old = json.loads(page.evaluate("localStorage.getItem('sap-finance-auth')"))["state"]["access_token"]
        page.get_by_role("button", name="Sign out").click(); page.wait_for_url(f"{FE}/sap/finance/login", timeout=20000)
        check("sign-out clears the browser session and revokes the server session (old token 401)", api("GET", "/sap/finance/overview", old).status_code == 401
              and page.evaluate("localStorage.getItem('sap-finance-auth')") in (None, '{"state":{"user":null,"access_token":null,"refresh_token":null},"version":0}'), page.evaluate("localStorage.getItem('sap-finance-auth')"))
        page.goto(f"{FE}/sap/finance/requests"); page.wait_for_url(f"{FE}/sap/finance/login", timeout=20000)
        check("after sign-out a Finance page redirects to the Finance login", True)
        check("no uncaught page errors", not errs, errs[:3])
        br.close()


try:
    run()
except Exception:
    traceback.print_exc(); RES.append(("RUN COMPLETED", False))
f = [r for r in RES if not r[1]]
print(f"\n{len(RES) - len(f)} passed, {len(f)} failed")
sys.exit(1 if f else 0)
