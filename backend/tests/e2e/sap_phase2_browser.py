"""Playwright run of the SAP Phase 2 workflow in real Chromium. Do not run this directly: `python -m tests.e2e.run_sap_phase2_browser` creates a
DISPOSABLE database, seeds it, starts a local backend (:8001, simulator gateway) and frontend (:3000) against it, runs this script and tears
everything down. Reads its seed data from the JSON file named by SAP_E2E_CONFIG. Prints PASS/FAIL per check."""
import io, json, os, subprocess, sys, tempfile, traceback
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import httpx
from pypdf import PdfWriter
from playwright.sync_api import sync_playwright, expect

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
D = json.load(open(os.environ["SAP_E2E_CONFIG"]))
FE, BE = os.environ.get("SAP_E2E_FRONTEND", "http://localhost:3000"), os.environ.get("SAP_E2E_BACKEND", "http://localhost:8001/api/v1")
for _u in (FE, BE):
    assert _u.startswith(("http://localhost", "http://127.0.0.1")), f"refusing to drive a non-local server: {_u}"
RES = []
TMP = tempfile.mkdtemp(prefix="sp2pdf_")

def make_pdf(name):
    w = PdfWriter(); w.add_blank_page(width=200, height=200); w.add_metadata({"/Title": name + tempfile.mktemp()[-8:]})
    p = f"{TMP}\\{name}.pdf"
    with open(p, "wb") as f: w.write(f)
    return p

def check(name, cond, detail=""):
    RES.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  -> {detail}"), flush=True)

def probe():
    out = subprocess.run([sys.executable, "-m", "tests.e2e.sap_probe", os.environ["SAP_E2E_CONFIG"]], capture_output=True, text=True, timeout=120, cwd=BACKEND_DIR)
    return json.loads(out.stdout.strip().splitlines()[-1])

def api(method, path, tok=None, **kw):
    h = {"Authorization": f"Bearer {tok}"} if tok else {}
    return httpx.request(method, BE + path, headers={**h, **kw.pop("headers", {})}, timeout=60, **kw)

def sap_login_api(portal, email):
    r = api("POST", f"/sap/auth/{portal}/login", json={"email": email, "password": D["pw"]})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]

def ui_login(page, portal, email):
    page.goto(f"{FE}/sap/admin/login" if portal == "admin" else f"{FE}/sap/login")
    page.fill("#sap-email", email); page.fill("#sap-password", D["pw"]); page.click("button[type=submit]")
    page.wait_for_url(f"{FE}/sap/admin" if portal == "admin" else f"{FE}/sap", timeout=30000)
    page.wait_for_selector("text=Sign out", timeout=20000)

def dialog_click(page, name):
    page.get_by_role("dialog").last.get_by_role("button", name=name, exact=True).click()

def run():
    with sync_playwright() as p:
        br = p.chromium.launch()
        actx = br.new_context(accept_downloads=True); sctx = br.new_context(accept_downloads=True)
        admin, stud = actx.new_page(), sctx.new_page()
        errs = []
        for pg, who in ((admin, "admin"), (stud, "student")):
            pg.on("pageerror", lambda e, who=who: errs.append(f"{who}: {e}"))
        pdf_clr1, pdf_clr2, pdf_rc1, pdf_rc2 = (make_pdf(n) for n in ("clr1", "clr2", "rc1", "rc2"))

        # ── portals sign in, separate sessions ─────────────────────────────────────────────────────────────
        ui_login(admin, "admin", D["admin"]); ui_login(stud, "student", D["stud1"])
        keys_a = admin.evaluate("Object.keys(localStorage)"); keys_s = stud.evaluate("Object.keys(localStorage)")
        check("admin portal signs in; only sap-admin-auth stored", "sap-admin-auth" in keys_a and "ams-auth" not in keys_a and "sap-student-auth" not in keys_a, keys_a)
        check("student portal signs in; only sap-student-auth stored", "sap-student-auth" in keys_s and "ams-auth" not in keys_s and "sap-admin-auth" not in keys_s, keys_s)
        check("admin portal has the Phase 2 navigation", all(admin.get_by_role("link", name=n, exact=True).count() >= 1 for n in ("Structures", "Batches", "Students", "Windows", "Clearance", "Fees", "Payments", "Admissions", "Audit")))

        # ── Stage B: admin opens the window and confirms eligibility ───────────────────────────────────────
        admin.goto(f"{FE}/sap/admin/windows"); admin.wait_for_selector(f"tr:has-text('{D['window_name']}')")
        row = admin.locator("tr", has_text=D["window_name"])
        check("window starts as draft; student cannot apply yet", row.get_by_text("draft", exact=False).count() >= 1)
        row.get_by_role("button", name="Open", exact=True).click()
        expect(admin.locator("tr", has_text=D["window_name"]).get_by_text("open", exact=False).first).to_be_visible(timeout=15000)
        admin.locator("tr", has_text=D["window_name"]).get_by_role("button", name="Eligibility").click()
        admin.wait_for_selector(f"text={D['stud1_name']}")
        admin.get_by_label(f"Select {D['stud1_name']}").check(); admin.get_by_label(f"Select {D['stud2_name']}").check()
        admin.get_by_role("button", name="Confirm 2 as eligible").click()
        admin.wait_for_selector("text=2 updated", timeout=15000)
        check("administrator confirmed eligibility for two students in the UI", True)
        admin.keyboard.press("Escape"); admin.get_by_label("Close").last.click()

        # ── student applies ───────────────────────────────────────────────────────────────────────────────
        stud.goto(f"{FE}/sap/admission"); stud.get_by_role("button", name="Apply").click()
        stud.wait_for_selector("text=Application submitted", timeout=15000)
        stud.reload(); stud.get_by_role("link", name="Open").first.click()
        stud.wait_for_selector("text=1. Clearance form")
        check("student applied; admission detail shows clearance 'Not submitted' and no fee yet", stud.get_by_text("Not submitted").count() >= 1 and stud.get_by_text("shown here once your clearance form is approved").count() == 1)
        check("payment section not offered before clearance approval", stud.get_by_text("3. Payment").count() == 0 and stud.get_by_role("button", name="I will pay offline").count() == 0)

        # ── Stage C: clearance submit -> return (remark) -> resubmit -> approve ───────────────────────────
        stud.set_input_files("input[type=file]", pdf_clr1); stud.get_by_role("button", name="Submit for review").click()
        stud.wait_for_selector("text=Clearance form submitted", timeout=15000)
        admin.goto(f"{FE}/sap/admin/clearance"); admin.wait_for_selector(f"tr:has-text('{D['stud1_name']}')")
        admin.locator("tr", has_text=D["stud1_name"]).get_by_role("button", name="Review").click()
        admin.wait_for_selector("text=Version 1")
        with admin.expect_download() as dl:
            admin.get_by_role("button", name="View / download PDF").first.click()
        check("administrator downloads the submitted PDF through the authorized endpoint", dl.value.suggested_filename.endswith(".pdf"))
        admin.get_by_role("button", name="Return for correction").first.click()
        btn = admin.get_by_role("dialog").last.get_by_role("button", name="Return to student")
        check("'Return to student' is disabled until a remark is typed", btn.is_disabled())
        admin.get_by_role("dialog").last.locator("textarea").fill("   ")
        check("a whitespace-only remark is still refused", btn.is_disabled())
        admin.get_by_role("dialog").last.locator("textarea").fill("The warden's signature is missing.")
        btn.click(); admin.wait_for_selector("text=Recorded", timeout=15000)
        stud.reload(); stud.wait_for_selector("text=Correction requested")
        check("student sees the correction remark and the upload control", stud.get_by_text("The warden's signature is missing.").count() >= 1 and stud.get_by_role("button", name="Submit for review").count() == 1)
        stud.set_input_files("input[type=file]", pdf_clr2); stud.get_by_role("button", name="Submit for review").click()
        stud.wait_for_selector("text=Clearance form submitted", timeout=15000)
        stud.reload(); stud.wait_for_selector("text=v2")
        check("both clearance versions remain visible to the student", stud.get_by_text("v1").count() >= 1 and stud.get_by_text("v2").count() >= 1)
        admin.keyboard.press("Escape")
        admin.goto(f"{FE}/sap/admin/clearance"); admin.locator("tr", has_text=D["stud1_name"]).get_by_role("button", name="Review").click()
        admin.wait_for_selector("text=Version 2")
        check("administrator sees the complete history (v1 returned with remark, v2 pending)", admin.get_by_text("Version 1", exact=True).count() == 1 and admin.get_by_text("The warden's signature is missing.").count() >= 1)
        admin.get_by_role("button", name="Approve", exact=True).first.click(); dialog_click(admin, "Approve")
        admin.wait_for_selector("text=Recorded", timeout=15000)

        # ── Stage D/E: fee shown, offline payment with a returned proof ───────────────────────────────────
        stud.reload(); stud.wait_for_selector("text=Amount due (full payment)")
        check("student sees the full fee (₹15,000.00) and payment options", stud.get_by_text("₹15,000.00").count() >= 1 and stud.get_by_role("button", name="I will pay offline").count() == 1)
        stud.get_by_role("button", name="I will pay offline").click(); stud.wait_for_selector("text=Offline payment recorded", timeout=15000)
        stud.wait_for_selector("text=Submit proof")
        check("offline instructions placeholder is explicit (AVFU has not supplied them)", stud.get_by_text("has not published offline payment instructions yet").count() == 1)
        stud.set_input_files("input[type=file]", pdf_rc1); stud.get_by_role("button", name="Submit proof").click()
        stud.wait_for_selector("text=Proof submitted for review", timeout=15000)
        stud.reload(); stud.wait_for_selector("text=Proof submitted — awaiting administrator review")
        check("a submitted receipt is shown as awaiting review, not paid", stud.get_by_text("Payment confirmed by administrator").count() == 0)
        admin.goto(f"{FE}/sap/admin/payments"); admin.get_by_role("button", name="Offline — evidence to review").click()
        admin.wait_for_selector(f"tr:has-text('{D['stud1_name']}')"); admin.locator("tr", has_text=D["stud1_name"]).get_by_role("button", name="Open").click()
        admin.wait_for_selector("text=Proof of payment")
        conf = admin.get_by_role("button", name="Verify against records and confirm payment")
        check("offline confirm is disabled until the administrator attests verification", conf.is_disabled())
        admin.get_by_role("button", name="Return for correction").click()
        admin.get_by_role("dialog").last.locator("textarea").fill("The receipt image is unreadable.")
        dialog_click(admin, "Return to student"); admin.wait_for_selector("text=Recorded", timeout=15000)
        stud.reload(); stud.wait_for_selector("text=Proof returned for correction")
        check("student sees 'returned for correction' with the remark (not 'failed')", stud.get_by_text("The receipt image is unreadable.").count() >= 1 and stud.get_by_text("Payment failed").count() == 0)
        stud.set_input_files("input[type=file]", pdf_rc2); stud.get_by_role("button", name="Submit proof").click()
        stud.wait_for_selector("text=Proof submitted for review", timeout=15000)
        stud.reload(); stud.wait_for_selector("text=v2")
        check("both proof versions are retained for the student", stud.get_by_text("v1").count() >= 1 and stud.get_by_text("v2").count() >= 1)
        admin.keyboard.press("Escape")
        admin.goto(f"{FE}/sap/admin/payments"); admin.get_by_role("button", name="Offline — evidence to review").click()
        admin.locator("tr", has_text=D["stud1_name"]).get_by_role("button", name="Open").click(); admin.wait_for_selector("text=Version 2")
        check("administrator sees both proof versions and the earlier return remark", admin.get_by_text("Version 1", exact=True).count() == 1 and admin.get_by_text("The receipt image is unreadable.").count() >= 1)
        admin.get_by_label("I have verified this proof against the institution's payment records.", exact=False).check()
        admin.get_by_role("button", name="Verify against records and confirm payment").click()
        admin.wait_for_selector("text=Verified and confirmed", timeout=15000)
        st = probe()["stud1"]
        check("DB: payment confirmed in ONE action with offline basis; obligation paid; evidence v1 returned / v2 accepted", st["payments"] == [["offline", "confirmed"]] and st["confirmations"] == ["offline_records_review"] and st["obligation"] == "paid" and st["evidence"] == [[1, "returned"], [2, "accepted"]], st)
        check("DB: payment confirmation did NOT complete the admission or advance progression", st["admission"] == "awaiting_confirmation" and st["term_seq"] == 1 and st["admission_progressions"] == 0, st)

        # ── Stage F: final admission confirmation ─────────────────────────────────────────────────────────
        admin.keyboard.press("Escape")
        admin.goto(f"{FE}/sap/admin/admissions"); admin.wait_for_selector(f"tr:has-text('{D['stud1_name']}')")
        admin.locator("tr", has_text=D["stud1_name"]).get_by_role("button", name="Open").click(); admin.wait_for_selector("text=Checks")
        admin.get_by_role("button", name="Confirm admission").click(); admin.locator("[data-sonner-toast]", has_text="Admission confirmed and progression advanced").first.wait_for(timeout=20000)
        st = probe()["stud1"]
        check("DB: admission completed and progression advanced exactly once (term 1 -> 2)", st["admission"] == "completed" and st["term_seq"] == 2 and st["admission_progressions"] == 1, st)
        stud.reload(); stud.wait_for_selector("text=Admission confirmed")
        check("student portal shows the confirmed admission", stud.get_by_text("Your semester admission has been confirmed").count() == 1)
        check("clearance history in DB: returned then approved, two versions", st["clearance_decisions"] == ["returned", "approved"] and st["clearance_versions"] == 2, st)

        # ── second student: ONLINE payment through the simulator ──────────────────────────────────────────
        t2 = sap_login_api("student", D["stud2"]); ta = sap_login_api("admin", D["admin"])
        win = D["window_id"]
        adm = api("POST", "/sap/student/admissions", t2, json={"window_id": win}).json()["id"]
        api("POST", f"/sap/student/admissions/{adm}/clearance", t2, files={"file": ("c.pdf", open(make_pdf("clr3"), "rb"), "application/pdf")})
        case = httpx.get(BE + "/sap/admin/clearance", headers={"Authorization": f"Bearer {ta}"}).json()["items"]
        cid = next(i["case_id"] for i in case if i["student"]["name"] == D["stud2_name"])
        assert api("POST", f"/sap/admin/clearance/{cid}/approve", ta, json={}).status_code == 200
        s2 = br.new_context().new_page(); ui_login(s2, "student", D["stud2"]); s2.goto(f"{FE}/sap/admission/{adm}")
        s2.wait_for_selector("text=Pay online"); s2.get_by_role("button", name="Pay ₹15,000.00 online").click()
        s2.wait_for_url(f"{FE}/sap/payments/simulator*", timeout=20000)
        check("online payment starts and redirects to the (dev) simulator page", "ref=SIM-" in s2.url)
        s2.get_by_role("button", name="Pay successfully").click(); s2.wait_for_url(f"{FE}/sap/payments/return*", timeout=20000)
        s2.wait_for_selector("text=It will count once an administrator confirms it", timeout=20000)
        check("return page: verified by the SERVER, shown as awaiting administrator confirmation (not paid)", s2.get_by_text("It will count once an administrator confirms it.").count() == 1 and s2.get_by_text("Payment confirmed by administrator").count() == 0)
        st2 = probe()["stud2"]
        check("DB: payment gateway_verified with an accepted verification; obligation still issued; admission not advanced", st2["payments"] == [["online", "gateway_verified"]] and st2["verifications"] >= 1 and st2["obligation"] == "issued" and st2["admission"] == "clearance_approved" and st2["term_seq"] == 1, st2)
        # the URL's claims are ignored: a forged "success" page visit cannot change anything
        ref = s2.url.split("ref=")[1].split("&")[0]
        s2.goto(f"{FE}/sap/payments/return?ref={ref}&status=failed&paid=false"); s2.wait_for_selector("text=It will count once an administrator confirms it")
        check("a return URL claiming 'failed' is ignored; the server's status is shown", s2.get_by_text("It will count once an administrator confirms it.").count() == 1)
        admin.keyboard.press("Escape"); admin.goto(f"{FE}/sap/admin/payments"); admin.get_by_role("button", name="Online — awaiting confirmation").click(); admin.wait_for_selector(f"tr:has-text('{D['stud2_name']}')")
        admin.locator("tr", has_text=D["stud2_name"]).get_by_role("button", name="Open").click(); admin.wait_for_selector("text=Gateway verification")
        check("administrator sees the gateway verification details (signature, status query, amount, hash)", admin.get_by_text("Response hash").count() == 1 and admin.get_by_text("SIMULATED").count() >= 1)
        admin.get_by_role("button", name="Confirm payment").click(); admin.locator("[data-sonner-toast]", has_text="Payment confirmed.").first.wait_for(timeout=15000)
        s2.goto(f"{FE}/sap/payments/return?ref={ref}"); s2.wait_for_selector("text=Payment confirmed by administrator")
        st2 = probe()["stud2"]
        check("DB: online confirmation recorded with gateway basis; admission awaiting_confirmation (not completed)", st2["confirmations"] == ["gateway_verification"] and st2["admission"] == "awaiting_confirmation" and st2["term_seq"] == 1, st2)
        admin.keyboard.press("Escape"); admin.goto(f"{FE}/sap/admin/admissions"); admin.locator("tr", has_text=D["stud2_name"]).get_by_role("button", name="Open").click()
        admin.get_by_role("button", name="Confirm admission").click(); admin.locator("[data-sonner-toast]", has_text="Admission confirmed and progression advanced").first.wait_for(timeout=20000)
        st2 = probe()["stud2"]
        check("DB: second admission completed; progression advanced once", st2["admission"] == "completed" and st2["term_seq"] == 2 and st2["admission_progressions"] == 1, st2)

        # ── Phase 3: reconciliation overview (no worker runs in this harness; reconciliation is run by the administrator) ──
        admin.keyboard.press("Escape"); admin.goto(f"{FE}/sap/admin/payments"); admin.wait_for_selector("text=Payments by status")
        check("admin payments opens on the overview: status counts, worker health and reconciliation panels", admin.get_by_text("Expiry worker").count() >= 1 and admin.get_by_text("Reconciliation", exact=True).count() >= 1)
        check("no worker has reported in this harness, and the page says so (an unhealthy worker cannot go unnoticed)", admin.get_by_text("Never reported").count() >= 1)
        admin.get_by_role("button", name="Run reconciliation now").click(); admin.locator("[data-sonner-toast]", has_text="Reconciliation finished").first.wait_for(timeout=30000)
        admin.reload(); admin.wait_for_selector("text=Last pass:")
        check("an administrator-triggered reconciliation pass ran and is shown (it credits nothing)", admin.get_by_text("Last pass:").count() == 1 and admin.get_by_text("never credits, refunds, reverses or confirms anything").count() >= 1)
        admin.get_by_role("button", name="Reconciliation findings").click(); admin.wait_for_selector("text=Open reconciliation findings")
        check("the findings queue renders (confirmed payments of finished admissions raise no finding)", admin.get_by_text("Open reconciliation findings").count() == 1)

        # ── portal isolation ──────────────────────────────────────────────────────────────────────────────
        stud.goto(f"{FE}/sap/admin/payments"); stud.wait_for_url(f"{FE}/sap/admin/login", timeout=20000)
        check("a student session cannot open an admin page (sent to the admin login)", "Sign out" not in stud.inner_text("body"))
        tok_s = json.loads(stud.evaluate("localStorage.getItem('sap-student-auth')"))["state"]["access_token"]
        tok_a = json.loads(admin.evaluate("localStorage.getItem('sap-admin-auth')"))["state"]["access_token"]
        check("student token: admin API 403, own API 200", api("GET", "/sap/admin/payments", tok_s).status_code == 403 and api("GET", "/sap/student/status", tok_s).status_code == 200)
        check("admin token: student API 403, own API 200", api("GET", "/sap/student/status", tok_a).status_code == 403 and api("GET", "/sap/admin/payments", tok_a).status_code == 200)
        admin.goto(f"{FE}/sap/admission"); admin.wait_for_url(f"{FE}/sap/login", timeout=20000)
        check("an admin session cannot open a student page", True)
        ams = api("POST", "/auth/login", json={"email": D["stud1"], "password": D["pw"]})
        ams_tok = ams.json()["access_token"] if ams.status_code == 200 else None
        check("an AMS session token cannot use SAP endpoints (student and admin)", ams_tok is not None and api("GET", "/sap/student/status", ams_tok).status_code == 403 and api("GET", "/sap/admin/payments", ams_tok).status_code == 403)
        # student cannot read another student's file or admission
        other_adm = next(i for i in api("GET", "/sap/admin/admissions?status=completed", tok_a).json()["items"] if i["student"]["name"] == D["stud2_name"])["id"]
        rr = api("GET", f"/sap/student/admissions/{other_adm}", tok_s)
        check("student 1 cannot read student 2's admission (404)", rr.status_code == 404, f"{rr.status_code} {rr.text[:120]}")
        # logout revokes
        s2.goto(f"{FE}/sap/admission"); s2.wait_for_selector("text=Sign out")
        tok2 = json.loads(s2.evaluate("localStorage.getItem('sap-student-auth')"))["state"]["access_token"]
        s2.get_by_role("button", name="Sign out").click(); s2.wait_for_url(f"{FE}/sap/login", timeout=20000)
        check("sign-out revokes the server session (old access token 401)", api("GET", "/sap/student/status", tok2).status_code == 401)
        check("no uncaught page errors", not errs, errs[:3])
        br.close()

try:
    run()
except Exception:
    traceback.print_exc(); RES.append(("RUN COMPLETED", False))
f = [r for r in RES if not r[1]]
print(f"\n{len(RES) - len(f)} passed, {len(f)} failed")
sys.exit(1 if f else 0)
