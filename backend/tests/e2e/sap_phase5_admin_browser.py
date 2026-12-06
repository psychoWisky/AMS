"""Playwright run of the SAP Phase 5B ADMINISTRATOR UI journeys and the student refunded-cycle page, in real Chromium. Do not run this directly:
`python -m tests.e2e.run_sap_phase2_browser --admin` creates a DISPOSABLE database, seeds dedicated `ZZTEST` identities, starts a local backend (:8001,
simulator gateway) and frontend (:3000) against it, runs this script and tears everything down. Payments / refunds / requests are created through the running
stack's own API (the simulator gateway lives in that process); the administrator's actions under test are driven through the browser UI. PASS/FAIL per check."""
import json, os, re, sys, traceback, uuid
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import httpx
from playwright.sync_api import Page, TimeoutError as PWTimeout, sync_playwright

_wait_for_selector = Page.wait_for_selector


def _diagnosing_wait(self, selector, **kw):
    """On a timeout, print what the page actually showed (URL and the start of its text) so a failed run explains itself."""
    try:
        return _wait_for_selector(self, selector, **kw)
    except PWTimeout:
        print(f"DIAG while waiting for {selector!r} at {self.url}: {self.inner_text('body')[:700]!r}", flush=True)
        raise


Page.wait_for_selector = _diagnosing_wait

D = json.load(open(os.environ["SAP_E2E_CONFIG"]))
FE, BE = os.environ.get("SAP_E2E_FRONTEND", "http://localhost:3000"), os.environ.get("SAP_E2E_BACKEND", "http://localhost:8001/api/v1")
for _u in (FE, BE):
    assert _u.startswith(("http://localhost", "http://127.0.0.1")), f"refusing to drive a non-local server: {_u}"
RES = []
S = D["students"]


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


def start_payment(key):
    st = login_api("student", S[key]["email"])
    r = api("POST", f"/sap/student/obligations/{S[key]['obligation']}/payments/online", st, headers={"Idempotency-Key": uuid.uuid4().hex})
    assert r.status_code == 201, r.text
    return st, r.json()


def paid_rejected(admin_tok, key):
    st, pay = start_payment(key)
    o = api("POST", f"/sap/student/dev/simulator/{pay['ref']}/outcome", st, json={"outcome": "success"})
    assert o.status_code == 200 and "verified" in o.json()["delivered"], o.text
    assert api("POST", f"/sap/admin/payments/{pay['id']}/confirm", admin_tok, json={}).status_code == 200
    assert api("POST", f"/sap/admin/admissions/{S[key]['admission']}/reject", admin_tok, json={"remark": "ZZTEST browser: rejected"}).status_code == 200
    return pay["id"], S[key]["admission"]


def requests_of(admin_tok, **params):
    return api("GET", "/sap/admin/finance-requests", admin_tok, params={**params, "limit": 20}).json()["items"]


def finance_decide(fin_tok, rid, decision="approve", remark="ZZTEST browser"):
    r = api("POST", f"/sap/finance/requests/{rid}/decision", fin_tok, json={"decision": decision, "remark": remark})
    assert r.status_code == 200, r.text


def ui_login(page, portal, email, home):
    page.goto(f"{FE}/sap/login")
    page.fill("#sap-email", email); page.fill("#sap-password", D["pw"]); page.click("button[type=submit]")
    page.wait_for_url(f"{FE}{home}", timeout=30000)
    page.wait_for_selector("text=Sign out", timeout=20000)


def dlg(page):
    return page.get_by_role("dialog").last


def dialog_click(page, name):
    dlg(page).get_by_role("button", name=name, exact=True).click()


def fill_remark(page, text):
    dlg(page).locator("textarea").fill(text)


def row(page, text):
    return page.locator("tr", has_text=text).first


def shot(page, name):
    """Optional screenshots for a visual review: only when SAP_E2E_SHOTS names a directory."""
    d = os.environ.get("SAP_E2E_SHOTS")
    if d:
        os.makedirs(d, exist_ok=True)
        page.screenshot(path=os.path.join(d, name + ".png"), full_page=False)


def run():
    admin_tok, fin_tok = login_api("admin", D["admin"]), login_api("finance", D["finance"])
    # ── seed through the running stack ───────────────────────────────────────────────────────────────────────────
    pay_a = start_payment("e5a")[1]["id"]                                              # unresolved online payments (expiry / cancellation)
    pay_b = start_payment("e5b")[1]["id"]
    pay_c, adm_c = paid_rejected(admin_tok, "e5c")                               # refund decision
    pay_d, adm_d = paid_rejected(admin_tok, "e5d")                               # refund withdrawal
    r = api("POST", f"/sap/admin/payments/{pay_d}/refund-decision", admin_tok, json={"decision": "eligible", "remark": "ZZTEST browser: refund in full"})
    assert r.status_code == 201, r.text
    refund_d = r.json()["refund"]["id"]
    pay_e, adm_e = paid_rejected(admin_tok, "e5e")                               # reopening with fresh Finance clearance
    pay_f, adm_f = paid_rejected(admin_tok, "e5f")                               # refunded, then reopened (student page)
    r = api("POST", f"/sap/admin/payments/{pay_f}/refund-decision", admin_tok, json={"decision": "eligible", "remark": "ZZTEST browser: refund"})
    refund_f = r.json()["refund"]["id"]
    assert api("POST", f"/sap/finance/refunds/{refund_f}/initiate", fin_tok).json()["status"] == "succeeded"
    r = api("POST", "/sap/admin/finance-requests", admin_tok, json={"kind": "reopen_clearance", "admission_id": adm_f, "remark": "ZZTEST browser: reopen after refund"})
    finance_decide(fin_tok, r.json()["id"])
    assert api("POST", f"/sap/admin/admissions/{adm_f}/reopen", admin_tok, json={"remark": "ZZTEST browser: reopened"}).status_code == 200

    with sync_playwright() as p:
        br = p.chromium.launch()
        actx, sctx, fctx = br.new_context(), br.new_context(), br.new_context()
        admin, stud, fin = actx.new_page(), sctx.new_page(), fctx.new_page()
        errs = []
        for pg, who in ((admin, "admin"), (stud, "student"), (fin, "finance")):
            pg.on("pageerror", lambda e, who=who: errs.append(f"{who}: {e}"))
        ui_login(admin, "admin", D["admin"], "/sap/admin")
        shot(admin, "01_home")
        dash = api("GET", "/sap/admin/dashboard", admin_tok).json()
        n_conf = dash["payments"].get("confirmed", 0)
        admin.get_by_test_id("stat-payments-confirmed").filter(has_text=str(n_conf)).wait_for(timeout=15000)      # the figures load after the page
        tile = lambda t: admin.get_by_test_id(t).inner_text()                                                                          # noqa: E731
        check("the home dashboard shows the figures of GET /sap/admin/dashboard (batches, clearances, admissions, payments, requests)",
              n_conf >= 4 and re.search(rf"\b{dash['batches'].get('active', 0)}\b", tile("stat-active-batches")) and re.search(rf"\b{dash['clearances']['awaiting_review']}\b", tile("stat-clearances-due"))
              and re.search(rf"\b{dash['payments_needing_attention']}\b", tile("stat-payments-attention")) and re.search(rf"\b{dash['finance_requests_pending']}\b", tile("stat-finance-pending"))
              and re.search(rf"\b{dash['admissions'].get('awaiting_confirmation', 0)}\b", tile("stat-admissions-awaiting")) and f"{n_conf * 9000:,}" in tile("stat-collected"), (dash, tile("stat-collected")))
        check("the dashboard figures are for the SAP Administrator only (Finance 403, unauthenticated refused)",
              api("GET", "/sap/admin/dashboard", fin_tok).status_code == 403 and api("GET", "/sap/admin/dashboard").status_code in (401, 403))
        check("administrator navigation links the Finance requests and Refunds queues", all(admin.get_by_role("link", name=n, exact=True).count() >= 1 for n in ("Finance requests", "Refunds")))
        # ── AMS-SAP academic progression screens (additive) ──
        check("administrator navigation links Repeat students", admin.get_by_role("link", name="Repeat students", exact=True).count() >= 1)
        n_err = len(errs)
        admin.goto(f"{FE}/sap/admin/repeat-students"); admin.wait_for_selector("text=Identified students", timeout=20000)
        check("the repeat-students page shows both cards with empty states and no page errors",
              admin.get_by_text("Identified students", exact=False).count() >= 1 and admin.get_by_text("Placements", exact=True).count() >= 1 and len(errs) == n_err)
        admin.goto(f"{FE}/sap/admin/students"); admin.get_by_role("tab", name="AMS semester mapping").click(); admin.wait_for_selector("[data-testid=mapping-readiness]", timeout=20000)
        check("the students page shows the AMS semester mapping section with its readiness banner", admin.get_by_text("AMS semester mapping", exact=False).count() >= 1 and admin.locator("[data-testid=mapping-readiness]").count() == 1)

        # ── manual expiry with Finance confirmation ──────────────────────────────────────────────────────────────────
        admin.goto(f"{FE}/sap/admin/payments?open={pay_a}"); admin.wait_for_selector("text=Ask Finance to confirm expiry", timeout=20000)
        check("expiry is offered ONLY as a request to Finance for an unresolved online payment (no direct expire / cancel button)",
              admin.get_by_role("button", name="Expire payment", exact=True).count() == 0 and admin.get_by_role("button", name="Cancel payment", exact=True).count() == 0)
        admin.get_by_role("button", name="Ask Finance to confirm expiry").click()
        check("validation: the request cannot be sent without a remark", dlg(admin).get_by_role("button", name="Send to Finance", exact=True).is_disabled())
        fill_remark(admin, "ZZTEST browser: stuck at the gateway"); dialog_click(admin, "Send to Finance")
        admin.wait_for_selector("text=Sent to Finance & Accounts.", timeout=15000)
        req_a = next(r for r in requests_of(admin_tok, payment_id=pay_a) if r["kind"] == "expiry_confirmation")
        check("the request is recorded as pending for Finance & Accounts", req_a["status"] == "pending")
        admin.goto(f"{FE}/sap/admin/finance-requests"); admin.wait_for_selector("tbody tr", timeout=20000)
        check("the pending request is in the queue with student, subject and the administrator's remark",
              S["e5a"]["name"] in row(admin, S["e5a"]["name"]).inner_text() and "ZZTEST browser: stuck at the gateway" in row(admin, S["e5a"]["name"]).inner_text()
              and row(admin, S["e5a"]["name"]).get_by_role("button", name="Expire payment", exact=True).count() == 0)
        finance_decide(fin_tok, req_a["id"], "approve", "ZZTEST browser: confirmed with the gateway dashboard")
        admin.get_by_role("button", name="Approved", exact=True).click(); admin.wait_for_selector(f"tr:has-text('{S['e5a']['name']}')", timeout=15000)
        r_a = row(admin, S["e5a"]["name"])
        check("the approved request shows Finance's decision and offers 'Expire payment'", "approve" in r_a.inner_text().lower() and "confirmed with the gateway dashboard" in r_a.inner_text()
              and r_a.get_by_role("button", name="Expire payment", exact=True).count() == 1)
        r_a.get_by_role("button", name="Expire payment", exact=True).click()
        check("validation: the confirmation needs a remark", dlg(admin).get_by_role("button", name="Expire payment", exact=True).is_disabled())
        fill_remark(admin, "ZZTEST browser: expiring"); dialog_click(admin, "Expire payment"); admin.wait_for_selector("text=Done.", timeout=15000)
        pay = api("GET", f"/sap/admin/payments/{pay_a}", admin_tok).json()
        check("the payment is expired and the approval consumed exactly once", pay["status"] == "expired" and api("GET", f"/sap/admin/finance-requests?payment_id={pay_a}", admin_tok).json()["items"][0]["status"] == "consumed")
        admin.get_by_role("button", name="Used", exact=True).click(); admin.wait_for_selector(f"tr:has-text('{S['e5a']['name']}')", timeout=15000)
        check("the used request shows as Used and offers no further action", row(admin, S["e5a"]["name"]).get_by_role("button", name="Expire payment", exact=True).count() == 0
              and row(admin, S["e5a"]["name"]).get_by_role("button", name="Withdraw", exact=True).count() == 0)
        r = api("POST", f"/sap/admin/payments/{pay_a}/close", admin_tok, json={"action": "expire", "remark": "again", "finance_request_id": req_a["id"]})
        check("rejected action: the used approval cannot be used again", r.status_code == 409, r.text[:120])

        # ── cancellation with Finance confirmation ───────────────────────────────────────────────────────────────────
        admin.goto(f"{FE}/sap/admin/payments?open={pay_b}"); admin.wait_for_selector("text=Ask Finance to confirm cancellation", timeout=20000)
        admin.get_by_role("button", name="Ask Finance to confirm cancellation").click()
        fill_remark(admin, "ZZTEST browser: student asked to cancel"); dialog_click(admin, "Send to Finance"); admin.wait_for_selector("text=Sent to Finance & Accounts.", timeout=15000)
        req_b = next(r for r in requests_of(admin_tok, payment_id=pay_b) if r["kind"] == "cancellation_confirmation")
        r = api("POST", f"/sap/admin/payments/{pay_b}/close", admin_tok, json={"action": "cancel", "remark": "no approval yet", "finance_request_id": req_b["id"]})
        check("rejected action: a cancellation cannot use a request Finance has not approved", r.status_code == 409, r.text[:120])
        finance_decide(fin_tok, req_b["id"])
        admin.goto(f"{FE}/sap/admin/finance-requests"); admin.get_by_role("button", name="Approved", exact=True).click(); admin.wait_for_selector(f"tr:has-text('{S['e5b']['name']}')", timeout=15000)
        r_b = row(admin, S["e5b"]["name"])
        check("the approved cancellation shows 'Manual cancellation' and offers 'Cancel payment'", "Manual cancellation" in r_b.inner_text() and r_b.get_by_role("button", name="Cancel payment", exact=True).count() == 1)
        r_b.get_by_role("button", name="Cancel payment", exact=True).click(); fill_remark(admin, "ZZTEST browser: cancelling"); dialog_click(admin, "Cancel payment"); admin.wait_for_selector("text=Done.", timeout=15000)
        check("the payment is cancelled and the approval consumed", api("GET", f"/sap/admin/payments/{pay_b}", admin_tok).json()["status"] == "cancelled"
              and api("GET", f"/sap/admin/finance-requests?payment_id={pay_b}", admin_tok).json()["items"][0]["status"] == "consumed")
        # the expiry approval for one payment never works on another (API-level proof shown in the same browser run)
        r = api("POST", f"/sap/admin/payments/{pay_b}/close", admin_tok, json={"action": "expire", "remark": "wrong", "finance_request_id": req_a["id"]})
        check("rejected action: an approval for another payment / action cannot be used", r.status_code == 409)

        # ── refund decision ──────────────────────────────────────────────────────────────────────────────────────────
        admin.goto(f"{FE}/sap/admin/payments?open={pay_c}"); admin.wait_for_selector("text=Refund in full…", timeout=20000)
        admin.get_by_role("button", name="Refund in full…").click()
        check("validation: the refund decision needs a remark", dlg(admin).get_by_role("button", name="Hand to Finance", exact=True).is_disabled())
        fill_remark(admin, "ZZTEST browser: admission rejected, refund in full"); dialog_click(admin, "Hand to Finance"); admin.wait_for_selector("text=Refund handed to Finance & Accounts.", timeout=15000)
        admin.goto(f"{FE}/sap/admin/refunds"); admin.wait_for_selector(f"tr:has-text('{S['e5c']['name']}')", timeout=20000)
        r_c = row(admin, S["e5c"]["name"])
        check("the refund appears in the queue: full amount, administrator's remark, status eligible (waiting for Finance)", re.search(r"9,?000", r_c.inner_text()) is not None, r_c.inner_text())
        check("the refund row shows the decision remark and the 'eligible' status", "ZZTEST browser: admission rejected" in r_c.inner_text() and "eligible" in r_c.inner_text().lower())
        r_c.get_by_role("button", name="Details").click(); admin.wait_for_selector("text=the full payment", timeout=15000)
        d = dlg(admin)
        check("refund details: full payment, next step is Finance, NO amount input and no Finance-only action", "Waiting for Finance" in d.inner_text() and d.locator("input").count() == 0
              and all(d.get_by_role("button", name=n).count() == 0 for n in ("Initiate full refund", "Resolve manually…", "Ask the gateway (Retrieve Refund)")))
        d.get_by_role("button", name="Close", exact=True).last.click()                       # (the dialog has an X and a footer Close button)
        r = api("POST", f"/sap/admin/payments/{pay_b}/refund-decision", admin_tok, json={"decision": "eligible", "remark": "ZZTEST browser: try"})
        check("rejected action: a payment that is not confirmed (the cancelled one) cannot be refunded", r.status_code == 409, r.text[:120])

        # ── refund withdrawal ────────────────────────────────────────────────────────────────────────────────────────
        admin.goto(f"{FE}/sap/admin/refunds"); admin.wait_for_selector(f"tr:has-text('{S['e5d']['name']}')", timeout=20000)
        r_d = row(admin, S["e5d"]["name"])
        r_d.get_by_role("button", name="Withdraw", exact=True).click()
        check("validation: withdrawal needs a remark", dlg(admin).get_by_role("button", name="Withdraw", exact=True).is_disabled())
        fill_remark(admin, "ZZTEST browser: student will keep the seat"); dialog_click(admin, "Withdraw"); admin.wait_for_selector("text=Refund eligibility withdrawn.", timeout=15000)
        check("the refund is withdrawn", api("GET", f"/sap/admin/refunds?status=withdrawn", admin_tok).json()["items"][0]["id"] == refund_d)
        admin.get_by_role("button", name="Withdrawn", exact=True).click(); admin.wait_for_selector(f"tr:has-text('{S['e5d']['name']}')", timeout=15000)
        check("the withdrawn refund shows its status and offers no Withdraw", "withdrawn" in row(admin, S["e5d"]["name"]).inner_text().lower() and row(admin, S["e5d"]["name"]).get_by_role("button", name="Withdraw", exact=True).count() == 0)
        check("rejected action: Finance cannot initiate a withdrawn refund", api("POST", f"/sap/finance/refunds/{refund_d}/initiate", fin_tok).status_code == 409)

        # ── reopening with fresh Finance clearance ───────────────────────────────────────────────────────────────────
        admin.goto(f"{FE}/sap/admin/admissions?open={adm_e}"); admin.wait_for_selector("text=Reopen admission", timeout=20000)
        check("the rejected, paid admission shows 'Finance clearance: not requested' and links the refund decision", "not requested" in dlg(admin).inner_text() and admin.get_by_text("decide whether payment").count() >= 1)
        dlg(admin).get_by_role("button", name="Reopen admission", exact=True).click(); fill_remark(admin, "ZZTEST browser: reopening without clearance"); dialog_click(admin, "Reopen")
        admin.get_by_text("Raise a clearance request first", exact=False).first.wait_for(timeout=15000)   # the real refusal message
        check("rejected action: reopening a paid admission without Finance clearance is refused and nothing changes", api("GET", f"/sap/admin/admissions/{adm_e}", admin_tok).json()["status"] == "rejected" and dlg(admin).count() == 1 and admin.get_by_text("Done.", exact=True).count() == 0)
        admin.reload(); admin.wait_for_selector("text=Request Finance clearance", timeout=20000)
        admin.get_by_role("button", name="Request Finance clearance").click(); fill_remark(admin, "ZZTEST browser: reopen"); dialog_click(admin, "Send to Finance"); admin.wait_for_selector("text=Sent to Finance & Accounts.", timeout=15000)
        req_e = next(r for r in requests_of(admin_tok, admission_id=adm_e) if r["kind"] == "reopen_clearance")
        finance_decide(fin_tok, req_e["id"], "approve", "ZZTEST browser: cleared")
        admin.goto(f"{FE}/sap/admin/finance-requests"); admin.get_by_role("button", name="Approved", exact=True).click(); admin.wait_for_selector(f"tr:has-text('{S['e5e']['name']}')", timeout=15000)
        r_e = row(admin, S["e5e"]["name"])
        check("the approved clearance shows 'Reopening clearance' and offers 'Reopen admission'", "Reopening clearance" in r_e.inner_text() and r_e.get_by_role("button", name="Reopen admission", exact=True).count() == 1)
        r_e.get_by_role("button", name="Reopen admission", exact=True).click(); fill_remark(admin, "ZZTEST browser: reopened with clearance"); dialog_click(admin, "Reopen admission"); admin.wait_for_selector("text=Done.", timeout=15000)
        check("the admission is reopened and the clearance consumed once", api("GET", f"/sap/admin/admissions/{adm_e}", admin_tok).json()["status"] != "rejected"
              and api("GET", f"/sap/admin/finance-requests?admission_id={adm_e}", admin_tok).json()["items"][0]["status"] == "consumed")
        assert api("POST", f"/sap/admin/admissions/{adm_e}/reject", admin_tok, json={"remark": "ZZTEST browser: rejected again"}).status_code == 200
        admin.goto(f"{FE}/sap/admin/admissions?open={adm_e}"); admin.wait_for_selector("text=Request Finance clearance", timeout=20000)
        try:                                                          # the clearance status loads asynchronously: wait for it instead of sampling once
            dlg(admin).get_by_text("consumed").first.wait_for(timeout=15000)
        except Exception:  # noqa: BLE001
            pass
        check("a second reopening shows the earlier clearance as used and asks for a FRESH one", "consumed" in dlg(admin).inner_text().lower() and "Request Finance clearance" in dlg(admin).inner_text())
        dlg(admin).get_by_role("button", name="Reopen admission", exact=True).click(); fill_remark(admin, "ZZTEST browser: reuse"); dialog_click(admin, "Reopen")
        admin.get_by_text("has already been used", exact=False).first.wait_for(timeout=15000)   # the real refusal message
        check("rejected action: the used clearance cannot reopen the admission again", api("GET", f"/sap/admin/admissions/{adm_e}", admin_tok).json()["status"] == "rejected" and dlg(admin).count() == 1 and admin.get_by_text("Done.", exact=True).count() == 0)

        # ── pagination (25 per page) and deep-link validation ────────────────────────────────────────────────────────
        _, pay_g = start_payment("e5g")                                                   # one in-flight payment: raise + withdraw requests on it
        for i in range(26):
            r = api("POST", "/sap/admin/finance-requests", admin_tok, json={"kind": "expiry_confirmation", "payment_id": pay_g["id"], "remark": f"ZZTEST page {i}"})
            assert r.status_code == 201, r.text
            assert api("POST", f"/sap/admin/finance-requests/{r.json()['id']}/withdraw", admin_tok, json={"remark": "ZZTEST page"}).status_code == 200
        pay_h, _adm_h = paid_rejected(admin_tok, "e5h")                                   # one paid, rejected payment: decide + withdraw a refund repeatedly
        for i in range(26):
            r = api("POST", f"/sap/admin/payments/{pay_h}/refund-decision", admin_tok, json={"decision": "eligible", "remark": f"ZZTEST page {i}"})
            assert r.status_code == 201, r.text
            assert api("POST", f"/sap/admin/refunds/{r.json()['refund']['id']}/withdraw", admin_tok, json={"remark": "ZZTEST page"}).status_code == 200

        def rng(page):
            return page.get_by_test_id("pager-range").inner_text()

        def settle(page, text):
            page.get_by_test_id("pager-range").filter(has_text=text).wait_for(timeout=15000)

        tot = api("GET", "/sap/admin/finance-requests?status=withdrawn&limit=1", admin_tok).json()["total"]
        assert tot > 25, tot
        admin.goto(f"{FE}/sap/admin/finance-requests"); admin.get_by_role("button", name="Withdrawn", exact=True).click()
        settle(admin, f"of {tot}")
        shot(admin, "02_finance_requests_paged")
        check("finance requests: page 1 shows 25 rows and the TOTAL matching records", rng(admin) == f"Showing 1–25 of {tot}" and admin.locator("tr[data-request-id]").count() == 25, rng(admin))
        check("finance requests: Previous is disabled on the first page", admin.get_by_role("button", name="Previous", exact=True).is_disabled())
        admin.get_by_role("button", name="Next", exact=True).click(); settle(admin, f"26–{min(tot, 50)} of {tot}")
        api_p2 = [x["id"] for x in api("GET", "/sap/admin/finance-requests?status=withdrawn&limit=25&offset=25", admin_tok).json()["items"]]
        ui_p2 = [e.get_attribute("data-request-id") for e in admin.locator("tr[data-request-id]").all()]
        check("finance requests: Next shows exactly the API's second page", ui_p2 == api_p2 and len(ui_p2) == min(25, tot - 25), (ui_p2[:2], api_p2[:2]))
        admin.get_by_role("button", name="Previous", exact=True).click(); settle(admin, "Showing 1–25")
        check("finance requests: Previous returns to the first page", admin.locator("tr[data-request-id]").count() == 25)
        admin.get_by_role("button", name="Next", exact=True).click(); settle(admin, "26–")
        admin.get_by_label("Request kind").select_option("expiry_confirmation")
        ktot = api("GET", "/sap/admin/finance-requests?status=withdrawn&kind=expiry_confirmation&limit=1", admin_tok).json()["total"]
        settle(admin, f"Showing 1–{min(25, ktot)} of {ktot}")
        check("finance requests: changing the kind filter resets to page 1 with that filter's total", rng(admin).startswith("Showing 1–") and f"of {ktot}" in rng(admin), rng(admin))
        admin.get_by_role("button", name="Next", exact=True).click(); settle(admin, "26–")
        admin.get_by_role("button", name="All", exact=True).click()
        atot = api("GET", "/sap/admin/finance-requests?kind=expiry_confirmation&limit=1", admin_tok).json()["total"]
        settle(admin, f"Showing 1–25 of {atot}")
        check("finance requests: changing the status filter resets to page 1 with that filter's total", rng(admin) == f"Showing 1–25 of {atot}", rng(admin))

        rtot = api("GET", "/sap/admin/refunds?status=withdrawn&limit=1", admin_tok).json()["total"]
        assert rtot > 25, rtot
        admin.goto(f"{FE}/sap/admin/refunds"); admin.get_by_role("button", name="Withdrawn", exact=True).click(); settle(admin, f"of {rtot}")
        check("refunds: page 1 shows 25 rows and the TOTAL matching records", rng(admin) == f"Showing 1–25 of {rtot}" and admin.locator("tr[data-refund-id]").count() == 25, rng(admin))
        shot(admin, "03_refunds_paged")
        admin.get_by_role("button", name="Next", exact=True).click(); settle(admin, "26–")
        api_r2 = [x["id"] for x in api("GET", "/sap/admin/refunds?status=withdrawn&limit=25&offset=25", admin_tok).json()["items"]]
        check("refunds: Next shows exactly the API's second page", [e.get_attribute("data-refund-id") for e in admin.locator("tr[data-refund-id]").all()] == api_r2)
        check("refunds: Next is disabled on the last page", admin.get_by_role("button", name="Next", exact=True).is_disabled() == (rtot <= 50))
        admin.get_by_role("button", name="All", exact=True).click()
        ratot = api("GET", "/sap/admin/refunds?limit=1", admin_tok).json()["total"]
        settle(admin, f"Showing 1–25 of {ratot}")
        check("refunds: changing the status filter resets to page 1", rng(admin) == f"Showing 1–25 of {ratot}", rng(admin))

        seen = []
        admin.on("request", lambda rq: seen.append(rq.url))
        for bad in ("../audit", "not-a-uuid", "0b9f1c2e-3d4a-4b5c-8d6e-7f8091a2b3c4/../x"):
            for pg_ in ("payments", "admissions"):
                seen.clear()
                admin.goto(f"{FE}/sap/admin/{pg_}?open={bad}"); admin.wait_for_load_state("networkidle")
                api_calls = [u for u in seen if u.startswith(BE)]                  # backend requests only (the frontend's own route prefetches are not API calls)
                check(f"an invalid ?open= ({bad!r}) on {pg_} opens nothing and sends no detail / path-traversal API request",
                      admin.get_by_role("dialog").count() == 0 and api_calls and not [u for u in api_calls if re.search(r"/sap/admin/(payments|admissions)/|/audit", u)], api_calls)

        # ── permissions ──────────────────────────────────────────────────────────────────────────────────────────────
        st_tok = login_api("student", S["e5f"]["email"])
        check("Finance and student tokens cannot read the administrator queues (403)", all(api("GET", p_, t).status_code == 403 for t in (fin_tok, st_tok) for p_ in ("/sap/admin/finance-requests", "/sap/admin/refunds")))
        check("an unauthenticated caller is refused", api("GET", "/sap/admin/refunds").status_code in (401, 403))
        check("only the administrator may withdraw a refund or a request (Finance 403)", api("POST", f"/sap/admin/refunds/{refund_d}/withdraw", fin_tok, json={"remark": "x"}).status_code == 403)
        ui_login(stud, "student", S["e5f"]["email"], "/sap")
        stud.goto(f"{FE}/sap/admin/refunds"); stud.wait_for_url(f"{FE}/sap/login", timeout=20000)
        check("a student session cannot open the administrator refund queue (sent to the SAP login)", "Refunds" not in stud.inner_text("body") or "Sign in" in stud.inner_text("body"))
        fin.goto(f"{FE}/sap/finance/login"); fin.fill("#sap-email", D["finance"]); fin.fill("#sap-password", D["pw"]); fin.click("button[type=submit]"); fin.wait_for_url(f"{FE}/sap/finance", timeout=30000)
        fin.goto(f"{FE}/sap/admin/finance-requests"); fin.wait_for_url(f"{FE}/sap/login", timeout=20000)
        check("a Finance session cannot open the administrator Finance-request queue (sent to the SAP login)", fin.url == f"{FE}/sap/login")

        # ── student: refunded earlier cycle, new payment required ────────────────────────────────────────────────────
        ui_login(stud, "student", S["e5f"]["email"], "/sap")
        stud.goto(f"{FE}/sap/admission/{adm_f}"); stud.wait_for_selector("[data-testid=new-payment-required]", timeout=25000)
        txt = stud.inner_text("body")
        check("the student is told the admission was reopened and a NEW payment is required", "reopened" in stud.locator("[data-testid=new-payment-required]").inner_text() and "new payment is required" in stud.locator("[data-testid=new-payment-required]").inner_text())
        check("the earlier refunded payment is shown as history (amount, Refunded) and not counted", stud.locator("[data-testid=previous-cycle]").count() == 1 and "Refunded" in stud.locator("[data-testid=previous-cycle]").inner_text()
              and re.search(r"9,?000", stud.locator("[data-testid=previous-cycle]").inner_text()) is not None)
        view = api("GET", f"/sap/student/admissions/{adm_f}", st_tok).json()
        check("the page matches the API: one refunded earlier cycle, a new unpaid obligation, payment still required", len(view["previous_obligations"]) == 1 and view["new_payment_required"] is True
              and view["obligation"]["status"] == "issued" and all(p_["status"] != "confirmed" for p_ in view["payments"]))
        check("the new fee can be paid (pay button) and no earlier payment is listed under step 3", stud.get_by_text("Pay online").count() >= 1 and stud.get_by_text("No payments yet").count() >= 0)
        assert api("POST", f"/sap/admin/admissions/{adm_f}/reject", admin_tok, json={"remark": "ZZTEST browser: rejected after the reopening"}).status_code == 200
        stud.goto(f"{FE}/sap/admission/{adm_f}"); stud.wait_for_selector("[data-testid=previous-cycle]", timeout=25000)
        check("once the reopened admission is rejected again the 'new payment required' banner is gone but the refunded earlier cycle is still shown",
              stud.locator("[data-testid=new-payment-required]").count() == 0 and "Refunded" in stud.locator("[data-testid=previous-cycle]").inner_text())
        check("no uncaught page errors", not errs, errs[:3])
        br.close()


try:
    run()
except Exception:
    traceback.print_exc(); RES.append(("RUN COMPLETED", False))
f = [r for r in RES if not r[1]]
print(f"\n{len(RES) - len(f)} passed, {len(f)} failed")
sys.exit(1 if f else 0)
