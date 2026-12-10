"""Playwright run of the UG expansion journeys in real Chromium (AMS app). Do not run directly: `python -m tests.e2e.run_sap_phase2_browser --ug-expansion` creates a
DISPOSABLE database, seeds it (see `_seed_ug_expansion`), starts a local backend (UG_NONCREDIT_ENABLED + UG_INTERNSHIP_ENABLED, this process only) and the built frontend,
runs this script and tears everything down. Browser-driven here:
  (1) non-credit S / US: the teacher generates the gradesheet (no practical fields in the dialog) and grades S / US;
  (2) mandatory moderation: the CoE's publication is refused; the UG Incharge forms the committee and appoints Professors 1 and 2; Professor 1 proposes +3 theory grace
      with the live preview; Professor 2 and the Dean approve; publication is refused until the CoE recompiles; the CoE recompiles and publishes; the grace is shown;
  (3) VCC internship: the CoE forwards the eligible intern, the VCC Director enters S and submits, the CoE compiles and publishes, the student sees the final result."""
import json, os, sys
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import httpx
from playwright.sync_api import sync_playwright

D = json.load(open(os.environ["SAP_E2E_CONFIG"]))
FE, BE = os.environ.get("SAP_E2E_FRONTEND", "http://localhost:3000"), os.environ.get("SAP_E2E_BACKEND", "http://localhost:8001/api/v1")
for _u in (FE, BE):
    assert _u.startswith(("http://localhost", "http://127.0.0.1")), f"refusing to drive a non-local server: {_u}"
RES = []
N = D["names"]


def check(name, cond, detail=""):
    RES.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  -> {detail}"), flush=True)


def token(email):
    r = httpx.post(BE + "/auth/login", json={"email": email, "password": D["pw"]}, timeout=60)
    assert r.status_code == 200 and "access_token" in r.json(), r.text
    return r.json()["access_token"]


def get(path, tok):
    return httpx.get(BE + path, headers={"Authorization": f"Bearer {tok}"}, timeout=60)


def login(br, email):
    page = br.new_context().new_page()
    page.goto(f"{FE}/login")
    page.fill("input[type=email]", email); page.fill("input[type=password]", D["pw"]); page.click("button[type=submit]")
    page.wait_for_url(lambda u: "/login" not in u, timeout=30000)
    return page


def pick(page, selector, *parts):
    """Select the option of `selector` whose text contains every part."""
    page.wait_for_function("([s, p]) => [...document.querySelector(s).options].some(o => p.every(x => o.text.includes(x)))", arg=[selector, list(parts)], timeout=30000)
    value = page.evaluate("([s, p]) => [...document.querySelector(s).options].find(o => p.every(x => o.text.includes(x))).value", [selector, list(parts)])
    page.select_option(selector, value)


def toast(page, text):
    page.get_by_text(text).first.wait_for(timeout=20000)


def coe_group(coe):
    coe.goto(f"{FE}/ug-results")
    pick(coe, "select[aria-label='Professional year group']", "1st Professional", D["year_y"])
    coe.locator("tr", has_text=N["s1"]).first.wait_for(timeout=20000)


def select_both(coe):
    for k in ("s1", "s2"):
        coe.get_by_label(f"Select {N[k]}").check()


def run():
    with sync_playwright() as p:
        br = p.chromium.launch()

        # 1. non-credit S / US gradesheet
        t = login(br, D["fac1"])
        t.goto(f"{FE}/grading?offering={D['off_nc']}")
        t.get_by_role("button", name="Generate Gradesheet").click()
        t.get_by_text("Generate UG Gradesheet").wait_for(timeout=20000)
        modal = t.locator(".fixed.inset-0").inner_text()
        check("S / US dialog: explains S / US, asks no practical maximum / pass marks", "Satisfactory" in modal and "Maximum marks of each practical" not in modal and "Passing marks" not in modal, modal[:300])
        t.locator(".fixed.inset-0").get_by_role("button", name="Generate", exact=True).click()
        t.wait_for_selector("[data-testid=ug-su-grid]", timeout=30000)
        sid = t.url.split("sheet=")[-1].split("&")[0]
        sheet = get(f"/grading/sheets/{sid}", token(D["fac1"])).json()
        check("the created sheet is S / US with no components", sheet.get("grading_mode") == "su" and not (sheet.get("ug") or {}).get("practical_max"), json.dumps(sheet)[:300])
        t.get_by_label(f"Grade for {N['s1']}").select_option("S")
        t.get_by_label(f"Grade for {N['s2']}").select_option("US")
        t.get_by_role("button", name="Save Gradesheet").click()
        toast(t, "Gradesheet saved.")
        t.reload()
        t.wait_for_selector("[data-testid=ug-su-grid]", timeout=30000)
        got = (t.get_by_label(f"Grade for {N['s1']}").input_value(), t.get_by_label(f"Grade for {N['s2']}").input_value())
        check("S / US grades are saved and shown after a reload", got == ("S", "US"), got)

        # 1b. credit UG gradesheet: maxima / theory pass prefilled and editable; deleting the draft leaves the deleted sheet's page
        t.goto(f"{FE}/grading?offering={D['off_dl']}")
        t.get_by_role("button", name="Generate Gradesheet").click()
        t.get_by_text("Generate UG Gradesheet").wait_for(timeout=20000)
        pre = {k: t.locator(f"#ug-{k}").input_value() for k in ("imax", "pmax", "tmax", "tpass")}
        check("UG dialog: internal test, practical, theory paper maxima and theory pass prefilled (30 / 20 / 100 / 30)", pre == {"imax": "30", "pmax": "20", "tmax": "100", "tpass": "30"}, pre)
        t.locator("#ug-imax").fill("50"); t.locator("#ug-tmax").fill("80"); t.locator("#ug-tpass").fill("32")
        t.locator(".fixed.inset-0").get_by_role("button", name="Generate", exact=True).click()
        t.wait_for_url(lambda u: "sheet=" in u, timeout=30000)
        sid = t.url.split("sheet=")[-1].split("&")[0]
        ugd = (get(f"/grading/sheets/{sid}", token(D["fac1"])).json().get("ug") or {})
        check("the teacher's maxima and theory pass are stored on the sheet", ugd.get("raw_max", {}).get("it1") == 50 and ugd.get("raw_max", {}).get("th1") == 80 and ugd.get("theory_pass_marks") == 32, ugd)
        t.get_by_text("Theory ≥ 32/60").first.wait_for(timeout=30000)
        logs = []
        t.on("console", lambda m: logs.append(f"{m.type}: {m.text}"[:200]))
        t.on("framenavigated", lambda f: logs.append(f"nav: {f.url}") if f == t.main_frame else None)
        t.on("request", lambda r: logs.append(f"req: {r.method} {r.url}") if ("grading" in r.url or "_rsc" in r.url) else None)
        t.get_by_role("button", name="Delete Draft").click()
        t.locator("[role=dialog], .fixed.inset-0").get_by_role("button", name="Delete", exact=True).click()
        try:
            t.wait_for_url(lambda u: "sheet=" not in u, timeout=15000)
            t.get_by_role("button", name="Generate Gradesheet").wait_for(timeout=20000)
            left = True
        except Exception:  # noqa: BLE001
            left = False
        check("deleting a draft leaves the deleted gradesheet's page (back to the course)", left, t.url + " | " + " | ".join(logs[-25:]))
        check("the draft is gone", get(f"/grading/sheets/{sid}", token(D["fac1"])).status_code == 404)

        # 2. mandatory moderation
        coe = login(br, D["coe"])
        coe_group(coe)
        select_both(coe)
        coe.get_by_role("button", name="Publish selected").click()
        coe.wait_for_selector("[data-testid=ug-publish-errors]", timeout=20000)
        err = coe.locator("[data-testid=ug-publish-errors]").inner_text()
        check("publication refused before moderation (per student, with a link to UG Moderation)", "Moderation is pending" in err and "UG Moderation" in err, err[:300])

        inc = login(br, D["incv"])
        inc.goto(f"{FE}/ug-moderation")
        pick(inc, "select[aria-label='Academic year']", D["year_y"])
        pick(inc, "select[aria-label='UG programme']", D["prog_name"])
        inc.select_option("select[aria-label='Professional year']", "1")
        inc.get_by_role("button", name="Form committee").click()
        toast(inc, "Moderation committee formed.")
        inc.wait_for_selector("[data-testid=ug-mod-detail]", timeout=20000)
        for seat, fid in ((1, D["fac2_id"]), (2, D["fac3_id"])):
            inc.locator("[data-testid=ug-mod-detail]").get_by_role("button", name="Appoint").first.click()
            sel = f"select[aria-label='Faculty for Professor {seat}']"
            inc.wait_for_function("([s, v]) => [...document.querySelector(s).options].some(o => o.value === v)", arg=[sel, fid], timeout=20000)
            inc.select_option(sel, fid)
            inc.get_by_role("button", name="Save").click()
            toast(inc, "Member appointed.")
            inc.locator("[data-testid=ug-mod-detail]").get_by_text(f"Professor {seat}", exact=True).first.wait_for(timeout=20000)
        inc.wait_for_function("() => !document.querySelector('[data-testid=ug-mod-detail]').innerText.includes('Not appointed')", timeout=20000)
        check("the UG Incharge formed the committee and appointed Professors 1 and 2", "Not appointed" not in inc.locator("[data-testid=ug-mod-detail]").inner_text())

        p1 = login(br, D["fac2"])
        p1.goto(f"{FE}/ug-moderation")
        p1.get_by_role("button", name="Open").first.click()
        p1.wait_for_selector("[data-testid=ug-mod-proposal-form]", timeout=30000)
        p1.select_option("select[aria-label='Course']", D["off_gA"])
        p1.select_option("select[aria-label='Component']", "theory")
        p1.fill("input[aria-label='Grace marks']", "3")
        p1.get_by_text("F → Pass").first.wait_for(timeout=20000)
        prev = p1.locator("[data-testid=ug-mod-proposal-form]").inner_text()
        check("Professor 1 sees the live preview (2 students, 1 F → Pass)", "2 student(s)" in prev and "1 F → Pass" in prev, prev[:400])
        p1.get_by_role("button", name="Send to Professor 2").click()
        toast(p1, "Proposal sent to Professor 2.")

        p2 = login(br, D["fac3"])
        p2.goto(f"{FE}/ug-moderation")
        p2.get_by_role("button", name="Open").first.click()
        p2.get_by_role("button", name="Approve (Professor 2)").click()
        toast(p2, "Approved and sent to the Dean.")

        dean = login(br, D["dean"])
        dean.goto(f"{FE}/ug-moderation")
        dean.get_by_role("button", name="Open").first.click()
        dean.get_by_role("button", name="Final approval (Dean)").click()
        toast(dean, "Moderation approved.")
        dean.get_by_text("Moderated", exact=False).first.wait_for(timeout=20000)
        hist = dean.locator("[data-testid=ug-mod-detail]").inner_text()
        check("Dean's approval recorded; the audit trail shows the approved proposal", "Approved moderation" in hist and "Theory" in hist, hist[:400])

        coe_group(coe)
        select_both(coe)
        coe.get_by_role("button", name="Publish selected").click()
        coe.wait_for_selector("[data-testid=ug-publish-errors]", timeout=20000)
        err = coe.locator("[data-testid=ug-publish-errors]").inner_text()
        check("after the Dean's approval publication still needs a recompile", "Recompile" in err, err[:300])
        select_both(coe)
        coe.get_by_role("button", name="Compile selected").click()
        toast(coe, "2 result(s) compiled.")
        select_both(coe)
        coe.get_by_role("button", name="Publish selected").click()
        toast(coe, "2 result(s) published.")
        s2row = coe.locator("tr", has_text=N["s2"]).first.inner_text()
        check("recompiled with grace: s2 (theory 29.5 + 3) passes", "Pass" in s2row, s2row)
        coe.locator("tr", has_text=N["s2"]).first.get_by_role("button", name="View").click()
        coe.wait_for_selector("[role=dialog] table", timeout=20000)
        dlg = coe.locator("[role=dialog]").inner_text()
        check("the result detail shows the grace as '+3.00 (moderation)'", "+3.00 (moderation)" in dlg, dlg[:400])
        coe.get_by_label("Close").click()

        # 3. VCC internship
        coe.goto(f"{FE}/ug-internship")
        coe.get_by_text("Forward eligible students to the VCC Director").wait_for(timeout=30000)
        pick(coe, "select[aria-label='UG programme']", D["prog_name"])
        pick(coe, "select[aria-label='Academic year']", D["year_x"])
        coe.get_by_label(f"Select {N['i1']}").check()
        coe.get_by_role("button", name="Forward 1 selected").click()
        toast(coe, "1 student(s) forwarded to the VCC Director.")
        vcc = login(br, D["vcc"])
        vcc.goto(f"{FE}/ug-internship")
        vcc.get_by_role("button", name="Open").first.click()
        vcc.get_by_label(f"Result for {N['i1']}").select_option("S")
        vcc.get_by_role("button", name="Save results").click()
        toast(vcc, "Internship results saved.")
        vcc.get_by_role("button", name="Submit to the CoE").click()
        toast(vcc, "Submitted to the Controller of Examination.")
        coe.goto(f"{FE}/ug-internship")
        coe.get_by_role("button", name="Open").first.click()
        coe.get_by_role("button", name="Compile final result").click()
        toast(coe, "Final results compiled.")
        coe.get_by_role("button", name="Publish", exact=True).click()
        toast(coe, "Final results published.")
        panel = coe.locator("[data-testid=ug-intern-batch]").inner_text()
        check("CoE compiled and published the internship batch (Satisfactory)", "Satisfactory" in panel, panel[:300])
        st = login(br, D["i1"])
        st.goto(f"{FE}/result-management")
        st.wait_for_selector("[data-testid=ug-final-result]", timeout=30000)
        fin = st.locator("[data-testid=ug-final-result]").inner_text()
        check("the student sees the published final result (internship completed)", "Final result" in fin and "omplete" in fin, fin[:300])
        br.close()
    bad = [n for n, ok in RES if not ok]
    print(f"\n{len(RES) - len(bad)} passed, {len(bad)} failed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(run())
