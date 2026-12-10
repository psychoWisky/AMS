"""Playwright run of the UG professional-year journeys in real Chromium (AMS app). Do not run directly: `python -m tests.e2e.run_sap_phase2_browser --ug` creates a DISPOSABLE
database, seeds the world (offering published, auto-enrolled students, the gradesheet chain through the CoE's theory marks via API), starts a local backend + frontend, runs this
script and tears everything down. Browser-driven here: (1) the administrator assigns a professional year (UG students page) and the student is auto-enrolled, (2) the Controller of
Examination compiles and publishes (UG Results page) - one student passes, one is Withheld, (3) the students look at their results / read-only courses (no registration).
The teacher / peer / HOD / Incharge approval chain and its 24-hour rule are covered by tests.test_ug_workflow over HTTP (their gradesheet UI is type-checked and built, not clicked)."""
import json, os, sys
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import httpx
from playwright.sync_api import sync_playwright

D = json.load(open(os.environ["SAP_E2E_CONFIG"]))
FE, BE = os.environ.get("SAP_E2E_FRONTEND", "http://localhost:3000"), os.environ.get("SAP_E2E_BACKEND", "http://localhost:8001/api/v1")
for _u in (FE, BE):
    assert _u.startswith(("http://localhost", "http://127.0.0.1")), f"refusing to drive a non-local server: {_u}"
RES = []


def check(name, cond, detail=""):
    RES.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  -> {detail}"), flush=True)


def token(email):
    r = httpx.post(BE + "/auth/login", json={"email": email, "password": D["pw"]}, timeout=60)
    assert r.status_code == 200 and "access_token" in r.json(), r.text
    return r.json()["access_token"]


def get(path, tok):
    return httpx.get(BE + path, headers={"Authorization": f"Bearer {tok}"}, timeout=60)


def post(path, tok, body=None, method="POST"):
    return httpx.request(method, BE + path, headers={"Authorization": f"Bearer {tok}"}, json=body, timeout=60)


def moderate():
    """Zero-grace moderation of the batch (mandatory before publication), through the API."""
    inc = token(D["incv"])
    r = post("/ug/moderation/committees", inc, {"calendar_id": D["cal"], "program_id": D["prog"], "professional_year": 1})
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    for seat, fid in ((1, D["fac2_id"]), (2, D["fac3_id"])):
        assert post(f"/ug/moderation/committees/{cid}/members", inc, {"seat": seat, "faculty_id": fid}, "PUT").status_code == 200
    r = post(f"/ug/moderation/committees/{cid}/proposals", token(D["fac2"]), {"no_grace": True, "remark": "ZZTEST e2e: no grace needed"})
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    assert post(f"/ug/moderation/proposals/{pid}/review", token(D["fac3"]), {"approve": True}).status_code == 200
    assert post(f"/ug/moderation/proposals/{pid}/dean", token(D["dean"]), {"approve": True}).json()["status"] == "approved"


def login(br, email):
    page = br.new_context().new_page()
    page.goto(f"{FE}/login")
    page.fill("input[type=email]", email); page.fill("input[type=password]", D["pw"]); page.click("button[type=submit]")
    page.wait_for_url(lambda u: "/login" not in u, timeout=30000)
    return page


def run():
    with sync_playwright() as p:
        br = p.chromium.launch()

        # 1. administrator assigns the year -> automatic enrolment
        s3_tok = token(D["s3"])
        check("before assignment the unassigned student has no UG courses", get("/ug/me", s3_tok).json().get("professional_year") in (None, 0) or not get("/ug/me", s3_tok).json().get("courses"), get("/ug/me", s3_tok).text)
        adm = login(br, D["adm"])
        adm.goto(f"{FE}/ug-students")
        adm.wait_for_selector("text=UG Professional Year", timeout=30000)
        row = adm.locator("tr", has_text=D["s3_name"]).first
        row.wait_for(timeout=20000)
        check("the unassigned student shows 'Not assigned'", "Not assigned" in row.inner_text(), row.inner_text())
        row.locator("select").select_option(label="1st Professional")
        adm.wait_for_selector("text=new enrolment", timeout=20000)
        adm.locator("tr", has_text=D["s3_name"]).first.get_by_text("1st Professional").first.wait_for(timeout=20000)
        me = get("/ug/me", s3_tok).json()
        check("the year is stored and the student is enrolled in the published UG offering without choosing anything", me.get("professional_year") == 1 and len(me.get("courses") or []) == 1, json.dumps(me)[:300])

        # 2. the CoE compiles and publishes
        coe = login(br, D["coe"])
        coe.goto(f"{FE}/ug-results")
        coe.wait_for_selector("select[aria-label='Professional year group']", timeout=30000)
        coe.wait_for_function("document.querySelector(\"select[aria-label='Professional year group']\").options.length > 1", timeout=20000)
        coe.select_option("select[aria-label='Professional year group']", index=1)
        coe.locator("tr", has_text=D["s1_name"]).first.wait_for(timeout=20000)
        for n in ("s1_name", "s2_name"):
            coe.get_by_label(f"Select {D[n]}").check()
        coe.get_by_role("button", name="Compile selected").click()
        coe.wait_for_selector("text=result(s) compiled", timeout=20000)
        coe.locator("tr", has_text=D["s1_name"]).get_by_text("compiled (v1)").wait_for(timeout=20000)
        t1 = coe.locator("tr", has_text=D["s1_name"]).first.inner_text()
        t2 = coe.locator("tr", has_text=D["s2_name"]).first.inner_text()
        check("compiled: s1 Pass, s2 Withheld (failed practical despite theory marks)", "Pass" in t1 and "Withheld" in t2, f"{t1!r} {t2!r}")
        coe.locator("tr", has_text=D["s2_name"]).first.get_by_role("button", name="View").click()
        coe.wait_for_selector("text=UG professional-year result", timeout=20000)
        coe.wait_for_selector("[role=dialog] table", timeout=20000)
        modal = coe.locator("[role=dialog]").inner_text()
        check("the detail shows /20 /40 /40 /60 /100 figures and the independent pass flags, no grade letters", all(x in modal for x in ("Internal /20", "Theory /60", "Practical pass", "Grade point")) and "Grade point" in modal and "Grade " not in modal.replace("Grade point", ""), modal[:400])
        coe.get_by_label("Close").click()
        for n in ("s1_name", "s2_name"):
            coe.get_by_label(f"Select {D[n]}").check()
        coe.get_by_role("button", name="Publish selected").click()
        coe.wait_for_selector("[data-testid=ug-publish-errors]", timeout=20000)
        err = coe.locator("[data-testid=ug-publish-errors]").inner_text()
        check("mandatory moderation: publication is refused before the Dean's approval", "Moderation is pending" in err, err[:300])
        moderate()                                          # committee + Professor 1 (zero grace) + Professor 2 + Dean, over the API (the screens: --ug-expansion)
        for n in ("s1_name", "s2_name"):
            coe.get_by_label(f"Select {D[n]}").check()
        coe.get_by_role("button", name="Compile selected").click()
        coe.wait_for_selector("text=result(s) compiled", timeout=20000)
        for n in ("s1_name", "s2_name"):
            coe.get_by_label(f"Select {D[n]}").check()
        coe.get_by_role("button", name="Publish selected").click()
        coe.wait_for_selector("text=result(s) published", timeout=20000)

        # 3. students
        s1 = login(br, D["s1"])
        s1.goto(f"{FE}/result-management")
        s1.wait_for_selector("[data-testid=ug-my-results]", timeout=30000)
        txt = s1.locator("[data-testid=ug-my-results]").inner_text()
        check("the passing student sees the published result with the converted marks", "Pass" in txt and "100" in txt, txt[:300])
        s2 = login(br, D["s2"])
        s2.goto(f"{FE}/result-management")
        s2.wait_for_selector("[data-testid=ug-my-results]", timeout=30000)
        txt2 = s2.locator("[data-testid=ug-my-results]").inner_text()
        check("the student with a failed course sees only the policy-allowed view (no course marks while withheld)", "Fail" not in txt2 and "Theory papers" not in txt2, txt2[:300])
        s1.goto(f"{FE}/course-registration")
        s1.wait_for_selector("text=Access Denied", timeout=30000)
        check("a UG student cannot open Course Registration (PG/PhD only; UG courses are allocated)", "Register" not in s1.inner_text("main").replace("Registration", ""), s1.inner_text("main")[:300])

        # 4. UG navigation: PG/PhD-only modules (incl. the generic Revised Requests) hidden for UG, unchanged for PG and PhD
        pg_only = ("Course Registration", "Advisory Committee", "PPW", "Synopsis", "Thesis Management", "Progress Report", "Comprehensive Exam", "Revised Requests")
        s1.goto(f"{FE}/dashboard")
        s1.locator("main").get_by_text("Migration Management").first.wait_for(timeout=30000)   # the module tiles have rendered
        s1.locator("main").get_by_text("Roll No.").first.wait_for(timeout=30000)
        side, body = s1.inner_text("aside"), s1.inner_text("main")
        nav = [l.strip() for l in side.splitlines()]
        check("UG sidebar: no PG/PhD-only module", not [m for m in pg_only if m in nav] and "My Courses" in nav and "Migration Management" in nav, nav)
        lines = [l.strip() for l in body.splitlines()]
        check("UG dashboard: no registration banner, no research-credit panel, no PG/PhD module tile", "Student Research Credit" not in body and "Course Registration:" not in body
              and not [m for m in pg_only if m in lines] and "Migration Management" in lines, [m for m in pg_only if m in lines])
        for path in ("/ppw", "/synopsis", "/research", "/thesis", "/progress-report", "/comprehensive-exam", "/revisions"):
            s1.goto(f"{FE}{path}")
            s1.wait_for_selector("text=Access Denied", timeout=30000)
        check("UG student: every PG/PhD-only route shows Access Denied", True)
        for who, lvl in (("spg", "PG"), ("sphd", "PhD")):
            pg = login(br, D[who])
            pg.goto(f"{FE}/dashboard")
            pg.locator("main").get_by_text("Revised Requests").first.wait_for(timeout=30000)   # the module tiles have rendered
            pnav = [l.strip() for l in pg.inner_text("aside").splitlines()]
            pbody = pg.inner_text("main")
            plines = [l.strip() for l in pbody.splitlines()]
            check(f"{lvl} sidebar unchanged: every PG/PhD module listed, incl. Revised Requests", all(m in pnav for m in pg_only), [m for m in pg_only if m not in pnav])
            check(f"{lvl} dashboard unchanged: every PG/PhD tile incl. Revised Requests, registration banner and research-credit panel",
                  all(m in plines for m in pg_only) and "Student Research Credit" in pbody and "Course Registration:" in pbody, [m for m in pg_only if m not in plines])
            pg.goto(f"{FE}/revisions")
            pg.wait_for_load_state("networkidle")
            check(f"{lvl} student can still open Revised Requests", "Access Denied" not in pg.inner_text("main"), pg.inner_text("main")[:200])

        # 5. Student Profile for the Veterinary UG Incharge: a department-less UG student is found; filters populated; Fishery student not visible
        inc = login(br, D["incv"])
        inc.goto(f"{FE}/students")
        inc.get_by_label("Search students").fill(D["s3_roll"])
        inc.locator("tr", has_text=D["s3_roll"]).first.wait_for(timeout=30000)
        check("UG Incharge finds the department-less UG student by roll number", True)
        inc.get_by_label("Search students").fill(D["s5_roll"])
        inc.wait_for_timeout(1000); inc.wait_for_load_state("networkidle")   # debounced search, then the request
        check("UG Incharge (Veterinary) does not see the Fishery UG student", inc.locator("tr", has_text=D["s5_roll"]).count() == 0)
        inc.locator("section label", has=inc.locator("span:text-is('Programme')")).locator("option").nth(1).wait_for(state="attached", timeout=30000)
        n = {lab: inc.locator("section label", has=inc.locator(f"span:text-is('{lab}')")).locator("select option").count()
             for lab in ("College", "Session Year", "Programme", "Academic Year", "Semester", "Department")}
        check("Student Profile filters: Session Year, Programme, Academic Year, Department populated (College needs a college<->programme mapping)", all(n[k] > 1 for k in ("Session Year", "Programme", "Academic Year", "Department")), n)
        br.close()
    bad = [n for n, ok in RES if not ok]
    print(f"\n{len(RES) - len(bad)} passed, {len(bad)} failed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(run())
