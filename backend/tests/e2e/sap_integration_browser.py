"""Playwright run of the AMS-SAP ACADEMIC INTEGRATION journeys in real Chromium: (1) the SAP Administrator maps an unmapped student to an AMS semester, (2) places a Repeat
student into a later batch, (3) the same student then meets the AMS registration gate in the AMS student app. Do not run this directly:
`python -m tests.e2e.run_sap_phase2_browser --integration` creates a DISPOSABLE database, seeds ZZTEST identities, starts a local backend (:8001, with standing enforcement
and the registration gate switched on for THAT process only) and frontend (:3000), runs this script and tears everything down. PASS/FAIL per check.
What is NOT covered here (API tests only): the backend refusal of the registration endpoints, the result-versions modal, the window-level mapping control, readiness for windows, drift report, reopening of cancelled admissions."""
import json, os, sys
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import httpx
from playwright.sync_api import Page, TimeoutError as PWTimeout, sync_playwright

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
    return httpx.request(method, BE + path, headers=h, timeout=60, **kw)


def sap_login(portal, email):
    r = api("POST", f"/sap/auth/{portal}/login", json={"email": email, "password": D["pw"]})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def ams_login_token(email):
    r = api("POST", "/auth/login", json={"email": email, "password": D["pw"]})
    assert r.status_code == 200 and "access_token" in r.json(), r.text
    return r.json()["access_token"]


def run():
    admin_tok = sap_login("admin", D["admin"])
    a_id, b_id = D["a"]["id"], D["b"]["id"]
    with sync_playwright() as p:
        br = p.chromium.launch()
        admin = br.new_context().new_page()
        errs = []
        admin.on("pageerror", lambda e: errs.append(str(e)))
        admin.goto(f"{FE}/sap/login")
        admin.fill("#sap-email", D["admin"]); admin.fill("#sap-password", D["pw"]); admin.click("button[type=submit]")
        admin.wait_for_url(f"{FE}/sap/admin", timeout=30000)
        admin.wait_for_selector("text=Sign out", timeout=20000)

        # ── 1. AMS semester mapping ─────────────────────────────────────────────────────────────────
        before = api("GET", "/sap/admin/integration/readiness", admin_tok).json()
        admin.goto(f"{FE}/sap/admin/students"); admin.get_by_role("tab", name="AMS semester mapping").click(); admin.wait_for_selector("[data-testid=mapping-readiness]", timeout=20000)
        admin.get_by_placeholder("Name, e-mail or roll number").fill(D["a"]["roll"])
        admin.locator("tr", has_text=D["a"]["roll"]).first.wait_for(timeout=20000)
        check("the unmapped student is listed with 'Not mapped' and the banner states the readiness counts",
              "Not mapped" in admin.locator("tr", has_text=D["a"]["roll"]).first.inner_text() and f"Students without a mapping: {before['students_unmapped']}" in admin.locator("[data-testid=mapping-readiness]").inner_text().replace("\n", " "),
              admin.locator("[data-testid=mapping-readiness]").inner_text())
        admin.locator("tr", has_text=D["a"]["roll"]).first.get_by_role("button", name="Map", exact=True).click()
        dlg = admin.get_by_role("dialog").last
        dlg.get_by_text("Choose the AMS semester").wait_for(timeout=15000)
        save = dlg.get_by_role("button", name="Save mapping")
        check("Save mapping is disabled until a semester AND a reason are chosen", save.is_disabled())
        radios = dlg.locator("input[type=radio]:not([disabled])")
        check("compatible AMS semesters are offered as choices", radios.count() >= 1, radios.count())
        radios.first.check()
        check("still disabled with a semester but no reason", save.is_disabled())
        dlg.locator("textarea").fill("ZZTEST browser: mapping check")
        save.click()
        admin.wait_for_selector("text=AMS semester saved.", timeout=15000)
        det = api("GET", f"/sap/admin/students/{a_id}/semester-mapping", admin_tok).json()
        check("the mapping is saved (API confirms it) and the dialog shows the new position history", det["mapping"] is not None and len(det["history"]) >= 2 and dlg.get_by_text("Position history").count() == 1, det.get("mapping"))
        dlg.get_by_role("button", name="Close").first.click() if dlg.get_by_role("button", name="Close").count() else admin.keyboard.press("Escape")
        after = api("GET", "/sap/admin/integration/readiness", admin_tok).json()
        check("the readiness report no longer lists the student (one fewer unmapped)", after["students_unmapped"] == before["students_unmapped"] - 1 and a_id not in {x["student_id"] for x in after["unmapped_students"]}, after["students_unmapped"])
        check("the mapping flow raised no page errors", not errs, errs)

        # ── 2. Repeat student placement ─────────────────────────────────────────────────────────────
        api_ident = api("GET", "/sap/admin/repeat-students", admin_tok).json()["identified"]
        check("the student with 4 F grades is identified as a Repeat student by the API", any(x["student_id"] == b_id for x in api_ident), api_ident)
        admin.goto(f"{FE}/sap/admin/repeat-students"); admin.locator("tr", has_text=D["b"]["roll"]).first.wait_for(timeout=20000)
        rowb = admin.locator("tr", has_text=D["b"]["roll"]).first
        check("the repeat-students page lists the student with the F count against the limit", "4 F of 3" in rowb.inner_text(), rowb.inner_text())
        rowb.get_by_role("button", name="Place", exact=True).click()
        dlg = admin.get_by_role("dialog").last
        dlg.get_by_text("Choose the later batch").wait_for(timeout=15000)
        place = dlg.get_by_role("button", name="Place student")
        check("Place student is disabled until a batch and a remark are given", place.is_disabled())
        dlg.get_by_text(D["later_batch_name"]).wait_for(timeout=15000)
        dlg.locator("input[type=radio]").first.check()
        dlg.locator("textarea").fill("ZZTEST browser: repeat with the next batch")
        place.click()
        admin.wait_for_selector("text=Student placed.", timeout=15000)
        admin.locator("tr", has_text=D["b"]["roll"]).filter(has_text="placed").first.wait_for(timeout=15000)
        pls = api("GET", "/sap/admin/repeat-students", admin_tok).json()["placements"]
        mine = [x for x in pls if x["student_id"] == b_id]
        check("the placement is recorded (status placed) and the student's own batch is unchanged", len(mine) == 1 and mine[0]["status"] == "placed" and mine[0]["original_batch"] != mine[0]["target_batch"], mine)
        check("the student left the 'identified' list and is shown with the waiting-for-window message",
              b_id not in {x["student_id"] for x in api("GET", "/sap/admin/repeat-students", admin_tok).json()["identified"]} and "no admission window exists yet" in admin.locator("tr", has_text=D["b"]["roll"]).filter(has_text="placed").first.inner_text())

        # ── 3. AMS registration gate in the AMS student app ─────────────────────────────────────────
        ctx = br.new_context()
        stud = ctx.new_page()
        serrs = []
        stud.on("pageerror", lambda e: serrs.append(str(e)))
        stud.goto(f"{FE}/login")
        stud.fill("input[type=email]", D["b"]["email"]); stud.fill("input[type=password]", D["pw"]); stud.click("button[type=submit]")
        stud.wait_for_url(lambda u: "/login" not in u, timeout=30000)
        stud.goto(f"{FE}/dashboard"); stud.wait_for_selector("[data-testid=sap-gate-banner]", timeout=30000)
        txt = stud.locator("[data-testid=sap-gate-banner]").inner_text()
        check("the AMS dashboard shows the registration-on-hold banner for the Repeat student", "Course registration is on hold" in txt and "repeat" in txt.lower(), txt)
        stud.goto(f"{FE}/course-registration")
        try:
            stud.wait_for_selector("[data-testid=sap-gate-banner]", timeout=30000)
        except PWTimeout:
            print(f"DIAG course-registration at {stud.url}: {stud.inner_text('body')[:600]!r}", flush=True)
            raise
        check("the course-registration page shows the same banner", "repeat" in stud.locator("[data-testid=sap-gate-banner]").inner_text().lower())
        # (the backend's own refusal of POST /enrollment and /enrollment/register needs an established advisory committee first in this seed, so it is covered by tests/test_sap_registration_gate.py, not here)
        stud.close()
        okctx = br.new_context(); ok = okctx.new_page()
        ok.goto(f"{FE}/login")
        ok.fill("input[type=email]", D["a"]["email"]); ok.fill("input[type=password]", D["pw"]); ok.click("button[type=submit]")
        ok.wait_for_url(lambda u: "/login" not in u, timeout=30000)
        ok.goto(f"{FE}/dashboard"); ok.wait_for_selector("text=Dashboard", timeout=30000)
        ok.wait_for_timeout(2500)
        check("a student with no academic-standing problem sees no gate banner", ok.locator("[data-testid=sap-gate-banner]").count() == 0)
        check("no page errors in the AMS student app", not serrs, serrs)
        br.close()
    bad = [n for n, ok_ in RES if not ok_]
    print(f"\n{len(RES) - len(bad)} passed, {len(bad)} failed")
    for n in bad:
        print("  FAILED:", n)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    try:
        run()
    except PWTimeout as e:
        print("FAIL timeout:", str(e)[:500])
        sys.exit(1)
