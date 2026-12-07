"""Playwright run of the UG GRADESHEET screens in real Chromium (AMS app). Do not run directly: `python -m tests.e2e.run_sap_phase2_browser --ug-sheet` creates a DISPOSABLE
database, seeds two published UG offerings and two year-1 students (no gradesheet), starts a local backend + frontend and runs this script.
Offering 1 - the whole chain through the UI: Course Teacher generates the gradesheet and enters internal / practical marks (incl. an out-of-range mark -> error), submits;
designated peer approves; HOD approves; Incharge approves; CoE enters both theory papers (incl. an attempt to finalise too early -> error) and finalises. At every stage the people who must
NOT act are checked (no Approve button / no edit inputs / not-found for an unassigned teacher).
Offering 2 - the 24-hour peer rule: before expiry the peer approval stays pending; after expiry the sheet advances to the HOD; the HOD and the Incharge remain mandatory (the
Incharge has no Approve button while the HOD is pending, the CoE none while the Incharge is pending). The clock is controlled by moving the cycle's stored deadline in the DISPOSABLE
database (the browser run uses a separate server process, so the in-process test clock of the HTTP tests is not reachable); the exact 23:59 / 24:01 boundary is in tests.test_ug_workflow."""
import asyncio, json, os, sys
from concurrent.futures import ThreadPoolExecutor
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import asyncpg
from playwright.sync_api import sync_playwright

D = json.load(open(os.environ["SAP_E2E_CONFIG"]))
FE = os.environ.get("SAP_E2E_FRONTEND", "http://localhost:3000")
assert FE.startswith(("http://localhost", "http://127.0.0.1")), FE
RES = []


def check(name, cond, detail=""):
    RES.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  -> {detail}"), flush=True)


def sql(q, *a):
    async def go():
        c = await asyncpg.connect(D["db"].replace("postgresql+asyncpg://", "postgresql://"))
        try:
            return await c.fetch(q, *a)
        finally:
            await c.close()
    with ThreadPoolExecutor(1) as ex:      # the sync Playwright API owns this thread's event loop
        return ex.submit(asyncio.run, go()).result()


def login(br, email):
    page = br.new_context().new_page()
    page.goto(f"{FE}/login")
    page.fill("input[type=email]", email); page.fill("input[type=password]", D["pw"]); page.click("button[type=submit]")
    page.wait_for_url(lambda u: "/login" not in u, timeout=30000)
    return page


def status(page):
    page.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
    return page.locator("span.rounded-full").filter(has_text="Awaiting").or_(page.locator("span.rounded-full").filter(has_text="Finalized")).or_(page.locator("span.rounded-full").filter(has_text="Draft")).first.inner_text()


def btn(page, name):
    return page.get_by_role("button", name=name, exact=True)


def toast(page):
    page.wait_for_selector("[data-sonner-toast]", timeout=15000)
    return page.locator("[data-sonner-toast]").last.inner_text()


def confirm(page, label):
    page.locator(".fixed.inset-0").get_by_role("button", name=label, exact=True).click()


def open_sheet(page, sid):
    page.goto(f"{FE}/grading?sheet={sid}")


def fill(page, student, label, value):
    page.get_by_label(f"{label} for {student}").fill(str(value))


def sheet_id(off):
    return str(sql("select id from ams_grade_sheets where offering_id = $1::uuid", off)[0]["id"])


def run():
    with sync_playwright() as p:
        br = p.chromium.launch()
        S1, S2 = D["s1_name"], D["s2_name"]

        # ── Offering 1: teacher ───────────────────────────────────────────────────────────────────────
        t = login(br, D["fac1"])
        t.goto(f"{FE}/grading?offering={D['off1']}")
        t.get_by_role("button", name="Generate Gradesheet").click()
        t.get_by_text("Generate UG Gradesheet").wait_for(timeout=20000)
        check("the UG generate dialog shows the fixed structure and a configurable practical maximum", t.locator("input[type=number]").first.input_value() == "20" and "theory" in t.locator(".fixed.inset-0").inner_text().lower())
        t.locator(".fixed.inset-0").get_by_role("button", name="Generate", exact=True).click()
        t.wait_for_timeout(2000)
        try:
            t.wait_for_selector("[data-testid=ug-grid]", timeout=20000)
        except Exception:
            print("DEBUG url", t.url, "|", t.inner_text("body")[600:1800].replace(chr(10), " / "), flush=True)
            raise
        sid = sheet_id(D["off1"])
        check("the new UG gradesheet is a Draft with both students and six teacher inputs per student (attendance + five marks) (no theory or grade inputs)",
              status(t) == "Draft" and t.locator("[data-testid=ug-grid] tbody tr").count() == 2 and t.locator("[data-testid=ug-grid] tbody input").count() == 12 and not t.get_by_label(f"Theory Paper 1 for {S1}").count(),
              status(t))
        check("no PG controls on a UG sheet (no PDF, no structure editing, no grade column)", not t.get_by_role("button", name="View / Print PDF").count() and not t.get_by_role("button", name="Edit Structure").count()
              and "Grade" not in t.locator("[data-testid=ug-grid] thead").inner_text().replace("Grade point", ""))
        # error handling: an out-of-range mark is refused by the server and nothing is saved
        fill(t, S1, "Internal 1", 31)
        btn(t, "Save Gradesheet").click()
        msg = toast(t)
        check("an out-of-range mark is rejected with a message", "30" in msg or "exceed" in msg.lower() or "between" in msg.lower() or "maximum" in msg.lower(), msg)
        check("nothing was stored for the rejected mark", sql("select count(*) c from ams_grade_entry_marks m join ams_grade_entries e on e.id = m.entry_id where e.sheet_id = $1::uuid and m.marks is not null", sid)[0]["c"] == 0)
        for stu in (S1, S2):
            fill(t, stu, "Attendance %", 90)
        for stu, it, pr in ((S1, (30, 30, 30), (20, 20)), (S2, (30, 24, 9), (8, 8))):
            for c, v in zip(("Internal 1", "Internal 2", "Internal 3"), it):
                fill(t, stu, c, v)
            for c, v in zip(("Practical 1", "Practical 2"), pr):
                fill(t, stu, c, v)
        btn(t, "Save Gradesheet").click()
        t.wait_for_function("document.body.innerText.includes('Gradesheet saved')", timeout=20000)
        t.wait_for_function("document.querySelector('[data-testid=ug-grid] tbody').innerText.includes('Pass')", timeout=20000)
        rows = {S1: None, S2: None}
        for i in range(2):
            tx = t.locator("[data-testid=ug-grid] tbody tr").nth(i).inner_text()
            rows[S1 if S1 in tx else S2] = tx
        check("server-calculated figures: s1 internal 20 / practical 40 / Practical pass; s2 internal 18 (best two of 30,24,9 = 10+8) / practical 16 / Practical fail",
              "20" in rows[S1] and "40" in rows[S1] and "≥20: Pass" in rows[S1] and "18" in rows[S2] and "16" in rows[S2] and "≥20: Fail" in rows[S2], rows)
        check("theory / total / course result stay blank until the CoE enters the papers", "≥30: Pass" not in rows[S1] and "Pass" not in rows[S1].replace("≥20: Pass", ""))
        # an unassigned teacher cannot see the sheet
        o = login(br, D["fac3"]); open_sheet(o, sid)
        o.wait_for_timeout(3000)
        check("an unassigned teacher cannot open the sheet (no marks grid)", not o.locator("[data-testid=ug-grid]").count(), o.inner_text("body")[:200])
        # submit
        t.reload(); t.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        t.get_by_role("button", name="Submit for Approval").click()
        confirm(t, "Submit")
        t.wait_for_function("document.body.innerText.includes('Awaiting Course Instructor')", timeout=20000)
        check("submitted: status 'Awaiting Course Instructor(s)', the marks are locked and the 24-hour peer deadline is shown",
              t.locator("[data-testid=ug-grid] tbody input").count() == 0 and "peer teacher can approve until" in t.inner_text("body"), t.inner_text("body")[:300])
        check("the signature panel names the peer teacher stage and has no DPGS", "Peer teacher (24h)" in t.inner_text("body") and "DPGS" not in t.inner_text("body"))

        # ── who must not act while the peer is pending ───────────────────────────────────────────────
        for who, label in (("hod1", "HOD"), ("incv", "Incharge"), ("coe", "CoE"), ("fac1", "the creator")):
            pg = login(br, D[who]); open_sheet(pg, sid); pg.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
            check(f"{label} sees the sheet read-only with no Approve / Finalise while the peer is pending", not btn(pg, "Approve").count() and not btn(pg, "Finalise").count() and pg.locator("[data-testid=ug-grid] tbody input").count() == 0)
        dp = login(br, D["dpgs"]); open_sheet(dp, sid); dp.wait_for_timeout(3000)
        check("DPGS has no access to a UG sheet", not dp.locator("[data-testid=ug-grid]").count())

        # ── peer ─────────────────────────────────────────────────────────────────────────────────────
        peer = login(br, D["fac2"])
        peer.goto(f"{FE}/grading")
        peer.get_by_text("Awaiting your approval as a course instructor").wait_for(timeout=20000)
        peer.locator("tr", has_text="ZZU").first.get_by_role("button", name="View Details").click()
        peer.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        check("the designated peer finds the sheet in the approval inbox and sees the entered marks read-only",
              peer.locator("[data-testid=ug-grid] tbody input").count() == 0 and btn(peer, "Approve").count() == 1 and btn(peer, "Revert").count() == 1)
        btn(peer, "Approve").click(); confirm(peer, "Approve")
        peer.wait_for_function("document.body.innerText.includes('Awaiting HOD')", timeout=20000)
        check("peer approval moves the sheet to the HOD", status(peer) == "Awaiting HOD")

        # ── HOD (mandatory); Incharge may not act yet ─────────────────────────────────────────────────
        inc = login(br, D["incv"]); open_sheet(inc, sid); inc.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        check("the Incharge cannot approve before the HOD (no Approve button)", not btn(inc, "Approve").count())
        hod2 = login(br, D["hod2"]); open_sheet(hod2, sid); hod2.wait_for_timeout(3000)
        check("another department's HOD cannot open the sheet", not hod2.locator("[data-testid=ug-grid]").count())
        hod = login(br, D["hod1"]); open_sheet(hod, sid); hod.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        check("the HOD sees the marks and an Approve button", btn(hod, "Approve").count() == 1 and hod.locator("[data-testid=ug-grid] tbody input").count() == 0)
        btn(hod, "Approve").click(); confirm(hod, "Approve")
        hod.wait_for_function("document.body.innerText.includes('Awaiting Incharge')", timeout=20000)
        check("HOD approval moves the sheet to the Incharge Academic Cell", status(hod) == "Awaiting Incharge Academic Cell")

        # ── Incharge ─────────────────────────────────────────────────────────────────────────────────
        fi = login(br, D["incf"]); open_sheet(fi, sid); fi.wait_for_timeout(3000)
        check("the Fishery UG Incharge (other programme) cannot open a Veterinary UG sheet", not fi.locator("[data-testid=ug-grid]").count())
        coe = login(br, D["coe"]); open_sheet(coe, sid); coe.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        check("the CoE cannot enter theory marks or finalise before the Incharge approves", not btn(coe, "Finalise").count() and coe.locator("[data-testid=ug-grid] tbody input").count() == 0)
        inc.reload(); inc.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        btn(inc, "Approve").click(); confirm(inc, "Approve")
        inc.wait_for_function("document.body.innerText.includes('Awaiting Controller')", timeout=20000)
        check("Incharge approval moves the sheet to the Controller of Examination", status(inc) == "Awaiting Controller of Examination")

        # ── CoE: theory papers + finalise ────────────────────────────────────────────────────────────
        coe.reload(); coe.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        check("the CoE gets exactly the two theory-paper inputs per student and no teacher inputs", coe.locator("[data-testid=ug-grid] tbody input").count() == 4 and coe.get_by_label(f"Theory Paper 1 for {S1}").count() == 1 and not coe.get_by_label(f"Internal 1 for {S1}").count())
        btn(coe, "Finalise").click(); confirm(coe, "Approve")
        msg = toast(coe)
        check("finalising before every theory paper is entered is refused with a message", "theory" in msg.lower(), msg)
        check("the sheet is still awaiting the CoE", status(coe) == "Awaiting Controller of Examination")
        fill(coe, S1, "Theory Paper 1", 100); fill(coe, S1, "Theory Paper 2", 100)
        fill(coe, S2, "Theory Paper 1", 60); fill(coe, S2, "Theory Paper 2", 60)
        btn(coe, "Save Theory Marks").click()
        coe.wait_for_function("document.body.innerText.includes('Theory marks saved')", timeout=20000)
        btn(coe, "Finalise").click(); confirm(coe, "Approve")
        coe.wait_for_function("document.body.innerText.includes('Finalized')", timeout=20000)
        coe.wait_for_selector("[data-testid=ug-grid]")
        rows = {}
        for i in range(2):
            tx = coe.locator("[data-testid=ug-grid] tbody tr").nth(i).inner_text()
            rows[S1 if S1 in tx else S2] = tx
        check("finalised: s1 theory 60 / total 100 / course Pass; s2 theory 18+24 = 42 pass but practical 16 fails, so the course Fails despite 42+16 = 58 total",
              "≥30: Pass" in rows[S1] and "100" in rows[S1] and rows[S1].replace("≥20: Pass", "").replace("≥30: Pass", "").count("Pass") == 1 and "≥30: Pass" in rows[S2] and "≥20: Fail" in rows[S2] and "F" in rows[S2].split() and "58" in rows[S2], rows)
        check("the finalised sheet is locked (no inputs, no Approve)", coe.locator("[data-testid=ug-grid] tbody input").count() == 0 and not btn(coe, "Finalise").count())
        check("no PG grade or points were written on the UG entries", sql("select count(*) c from ams_grade_entries e where e.sheet_id = $1::uuid and (e.grade_letter is not null or e.grade_points is not null or e.marks_percent is not null)", sid)[0]["c"] == 0)

        # ── Offering 2: 24-hour peer timeout ─────────────────────────────────────────────────────────
        t.goto(f"{FE}/grading?offering={D['off2']}")
        t.get_by_role("button", name="Generate Gradesheet").click(); t.get_by_text("Generate UG Gradesheet").wait_for(timeout=20000)
        t.locator(".fixed.inset-0").get_by_role("button", name="Generate", exact=True).click()
        t.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        sid2 = sheet_id(D["off2"])
        for stu in (S1, S2):
            fill(t, stu, "Attendance %", 90)
            for c in ("Internal 1", "Internal 2", "Internal 3", "Practical 1", "Practical 2"):
                fill(t, stu, c, 15)
        btn(t, "Save Gradesheet").click()
        t.wait_for_function("document.body.innerText.includes('Gradesheet saved')", timeout=20000)
        t.reload(); t.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        t.get_by_role("button", name="Submit for Approval").click(); confirm(t, "Submit")
        t.wait_for_function("document.body.innerText.includes('Awaiting Course Instructor')", timeout=20000)
        gap = sql("select extract(epoch from (c.instructor_deadline_at - c.submitted_at))/3600 as h from ams_gradesheet_cycles c where c.sheet_id = $1::uuid and c.status = 'open'", sid2)
        check("the peer window is 24 hours", gap and abs(float(gap[0]["h"]) - 24) < 0.1, gap)
        # before expiry (deadline 5 minutes ahead): everyone still sees the peer approval pending
        sql("update ams_gradesheet_cycles set instructor_deadline_at = now() + interval '5 minutes' where sheet_id = $1::uuid and status = 'open'", sid2)
        hod.goto(f"{FE}/grading?sheet={sid2}"); hod.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        check("before expiry the sheet still awaits the peer (the HOD cannot approve yet)", status(hod) == "Awaiting Course Instructor(s)" and not btn(hod, "Approve").count(), status(hod))
        # expiry (deadline 1 minute in the past): the next read advances the sheet to the HOD - and only to the HOD
        sql("update ams_gradesheet_cycles set instructor_deadline_at = now() - interval '1 minute' where sheet_id = $1::uuid and status = 'open'", sid2)
        hod.reload(); hod.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        check("after expiry the sheet advances to the HOD (peer shown as deemed approved)", status(hod) == "Awaiting HOD" and "auto-forwarded after 24 hours" in hod.inner_text("body"), hod.inner_text("body")[:400])
        check("the HOD approval is still mandatory: the HOD gets an Approve button", btn(hod, "Approve").count() == 1)
        inc.goto(f"{FE}/grading?sheet={sid2}"); inc.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        coe.goto(f"{FE}/grading?sheet={sid2}"); coe.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        check("the timeout did not bypass the HOD: the Incharge and the CoE have nothing to approve", not btn(inc, "Approve").count() and not btn(coe, "Finalise").count() and not btn(coe, "Approve").count())
        peer.goto(f"{FE}/grading?sheet={sid2}"); peer.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        check("the peer can no longer approve after expiry", not btn(peer, "Approve").count())
        btn(hod, "Approve").click(); confirm(hod, "Approve")
        hod.wait_for_function("document.body.innerText.includes('Awaiting Incharge')", timeout=20000)
        inc.reload(); inc.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        coe.reload(); coe.wait_for_selector("[data-testid=ug-grid]", timeout=30000)
        check("after the HOD, the Incharge approval is still mandatory (the CoE has nothing to do yet)", btn(inc, "Approve").count() == 1 and not btn(coe, "Finalise").count())
        btn(inc, "Approve").click(); confirm(inc, "Approve")
        inc.wait_for_function("document.body.innerText.includes('Awaiting Controller')", timeout=20000)
        check("the audit trail recorded the forwarding", sql("select count(*) c from ams_audit_logs where action = 'ug.gradesheet.peer_timeout_forwarded' and entity_id = $1", sid2)[0]["c"] == 1)
        br.close()
    bad = [n for n, ok in RES if not ok]
    print(f"\n{len(RES) - len(bad)} passed, {len(bad)} failed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(run())
