"""UG mixed P / F rule, confirmed by AVFU: the F obligations and the P obligation are SEPARATE. A passed supplementary (Revised gradesheet) removes that F from the current result (the original F and its
gradesheet stay in the history); it never clears the P course, which is repeated on its own with the next eligible batch. One failed supplementary repeats the whole professional year. Progression is
blocked until everything is cleared. Over HTTP on a DISPOSABLE loopback database. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.run_on_disposable tests.test_ug_mixed_pf"""
from tests import test_ug_workflow as T      # builds / reuses the disposable database and the UG world helpers (must come first)
from tests import test_ug_academic_rules as M
from tests import test_ug_component_repeat as C
from tests import sap_harness as H

from decimal import Decimal as D

from app.models.user import UserRole

W, api, uid = T.W, T.api, T.uid
A, B = "mxa", "mxb"                       # A: P + 3 F, all three supplementaries passed.  B: the same, but one supplementary is failed.
COURSES = {"mx1": (2, 1), "mx2": (1, 0), "mx3": (2, 0), "mx4": (1, 1), "mx5": (1, 0)}      # mx1 = the P course, mx2-mx4 = the F courses, mx5 = an unrelated passed course
CAL: dict = {}
S: dict = {}


async def t_world():
    await T.t_a_world()
    CAL[1], CAL[2] = W["cal"], await H.new_calendar("ug_mixed2", 2100)
    for k, (th, pr) in COURSES.items():
        await M.mk_course(k, th, pr)
    for k in (A, B):
        await T.mk(k, UserRole.STUDENT, W["d1"], W["pa"])
        assert (await api("PUT", f"/ug/students/{uid(k)}/professional-year", "adm", json={"professional_year": 1})).status_code == 200
    for k in COURSES:
        assert (await M.mk_off(f"{k}@1", CAL[1], k, 1))["eligible"] == 2


async def t_one_p_and_three_f_each_with_its_own_obligation():
    S["p"] = await M.run_sheet("mx1@1", {A: C.P50, B: C.P50})
    for c in ("mx2", "mx3", "mx4"):
        S[c] = await M.run_sheet(f"{c}@1", {A: C.THF, B: C.THF})
    S["u"] = await M.run_sheet("mx5@1", {A: M.PASS, B: M.PASS})
    for s in (A, B):
        st = (await C.history(s, "mx1"))[0]
        kinds = sorted(o["kind"] for o in st["owed"])
        assert st["outcome"] == "withheld" and st["f_count"] == 3 and st["f_limit"] == 3 and kinds == ["repeat_course", "supplementary", "supplementary", "supplementary"], st
        assert (await api("PUT", f"/ug/students/{uid(s)}/professional-year", "adm", json={"professional_year": 2})).status_code == 409


async def t_supplementaries_clear_the_f_courses_only_never_the_p_course():
    # all three passed for A (Theory Paper 2 repeated only); B passes two and fails the third
    th = {A: dict(C.THF, th=(10, 100)), B: dict(C.THF, th=(10, 100))}
    for c in ("mx2", "mx3"):
        S[c + "r"] = await M.run_sheet(f"{c}@1", th, gtype="revised", repeat={A: ["th2"], B: ["th2"]})
    S["mx4r"] = await M.run_sheet("mx4@1", {A: th[A], B: dict(C.THF, th=(10, 20))}, gtype="revised", repeat={A: ["th2"], B: ["th2"]})
    # A: every F is cleared from the CURRENT result ...
    a, hist = await C.history(A, "mx2")
    assert a["outcome"] == "withheld" and a["f_count"] == 0 and a["progression_allowed"] is False, a
    assert [o["kind"] for o in a["owed"]] == ["repeat_course"] and a["owed"][0]["course_number"].endswith("mx1"), a["owed"]       # ... and ONLY the P course is outstanding
    for c in ("mx2", "mx3", "mx4"):
        assert (await C.history(A, c))[1] == [("new", "F"), ("revised", "pass")], c                                                   # the original F stays in the history
        assert (await M.outcome(S[c], A))[0] == "F" and (await M.outcome(S[c + "r"], A))[:3] == ("pass", D("82.00"), D("8.200"))
        assert await H.scalar("select status from ams_grade_sheets where id = :i", i=S[c]) == "approved"
    assert (await C.history(A, "mx1"))[1] == [("new", "P")] and (await M.outcome(S["p"], A))[0] == "P"
    cur = {h["course_number"][-3:]: h["status"] for h in a["current"]} if "current" in a else None
    if cur is not None:
        assert cur == {"mx1": "P", "mx2": "pass", "mx3": "pass", "mx4": "pass", "mx5": "pass"}, cur
    # the retained marks of the supplementary come from the original attempt, not from the supplementary alone
    assert (await C.marks_of(S["mx2r"], A))["th1"] == (D("10.00"), await C.entry_id(S["mx2"], A))
    # the compiled result shows no F: P for the course to repeat, pass (revised attempt) for the rest; withheld, no GPA
    out = await M.compile_((A,), CAL[1], 1)
    assert not out["errors"] and out["compiled"][0]["outcome"] == "withheld", out
    res = (await api("GET", f"/ug/results/{out['compiled'][0]['result_id']}", "coe")).json()
    assert res["gpa"] is None and {c["course_number"][-3:]: c["status"] for c in res["courses"]} == {"mx1": "P", "mx2": "pass", "mx3": "pass", "mx4": "pass", "mx5": "pass"}, res["courses"]
    assert {c["course_number"][-3:]: c["attempt_kind"] for c in res["courses"]}["mx3"] == "revised"
    r = await api("PUT", f"/ug/students/{uid(A)}/professional-year", "adm", json={"professional_year": 2})
    assert r.status_code == 409 and "mx1" in r.text, r.text                                                                       # progression stays blocked: the P course is not repeated yet


async def t_one_failed_supplementary_repeats_the_whole_year():
    b, _ = await C.history(B, "mx4")
    assert b["outcome"] == "repeat_year" and "repeat_year" in {o["kind"] for o in b["owed"]} and b["progression_allowed"] is False, b
    assert (await C.history(B, "mx4"))[1] == [("new", "F"), ("revised", "F")] and (await C.history(B, "mx2"))[1] == [("new", "F"), ("revised", "pass")]
    assert (await api("PUT", f"/ug/students/{uid(B)}/professional-year", "adm", json={"professional_year": 2})).status_code == 409


async def t_next_batch_allocation_and_clearing_the_p_course():
    for c in COURSES:
        await M.mk_off(f"{c}@2", CAL[2], c, 1)
    a, b = W["u"][A], W["u"][B]
    assert await M.enrolled("mx1@2") == {a, b}, "A repeats the P course; B repeats the whole year"
    for c in ("mx2", "mx3", "mx4", "mx5"):
        assert await M.enrolled(f"{c}@2") == {b}, f"{c}: A's cleared F courses and the unrelated passed course are NOT repeated"
    # A repeats only mx1 (a New sheet of the next batch: nothing retained, the whole course is done again)
    S["p2"] = await M.run_sheet("mx1@2", {A: M.PASS, B: M.PASS})
    assert (await C.history(A, "mx1"))[1] == [("new", "P"), ("new", "pass")]
    st = (await C.history(A, "mx1"))[0]
    assert st["outcome"] == "pass" and st["owed"] == [] and st["progression_allowed"] is True, st
    # B still owes the rest of the year
    stb = (await C.history(B, "mx1"))[0]            # B repeated one course of the repeated year: the other four are still to be repeated (the year must NOT look cleared)
    assert stb["outcome"] == "withheld" and stb["progression_allowed"] is False and sorted(o["course_number"][-3:] for o in stb["owed"]) == ["mx2", "mx3", "mx4", "mx5"], stb
    assert (await api("PUT", f"/ug/students/{uid(B)}/professional-year", "adm", json={"professional_year": 2})).status_code == 409
    out = await M.compile_((A,), CAL[2], 1)
    assert not out["errors"] and out["compiled"][0]["outcome"] == "pass", out
    res = (await api("GET", f"/ug/results/{out['compiled'][0]['result_id']}", "coe")).json()
    kinds = {c["course_number"][-3:]: (c["attempt_no"], c["attempt_kind"], c["status"]) for c in res["courses"]}
    assert kinds["mx1"] == (2, "new", "pass") and all(kinds[c][2] == "pass" and kinds[c][0] == 1 for c in ("mx2", "mx3", "mx4", "mx5")) and kinds["mx3"][1] == "revised", kinds
    assert res["gpa"] is not None
    assert (await api("PUT", f"/ug/students/{uid(A)}/professional-year", "adm", json={"professional_year": 2})).status_code == 200          # progression only now
    # B repeats everything in the next academic year and then clears
    for c in ("mx2", "mx3", "mx4", "mx5"):
        await M.run_sheet(f"{c}@2", {B: M.PASS})
    st = (await C.history(B, "mx1"))[0]
    assert st["outcome"] == "pass" and st["owed"] == [], st
    # the history of the first academic year is intact
    assert (await C.history(B, "mx4"))[1][:2] == [("new", "F"), ("revised", "F")]
    assert (await M.outcome(S["mx4"], B))[0] == "F" and (await M.outcome(S["mx4r"], B))[0] == "F"


TESTS = [
    ("world: two year-1 students, five courses (1 P, 3 F, 1 unrelated)", t_world),
    ("one P and three F: separate obligations, progression blocked", t_one_p_and_three_f_each_with_its_own_obligation),
    ("three passed supplementaries clear the F courses (originals kept in history); the P course stays; progression blocked", t_supplementaries_clear_the_f_courses_only_never_the_p_course),
    ("one failed supplementary: whole-year repetition", t_one_failed_supplementary_repeats_the_whole_year),
    ("next batch repeats only the P course (A) / everything (B); clearing P allows progression; history intact", t_next_batch_allocation_and_clearing_the_p_course),
]

if __name__ == "__main__":
    T.entry("UG mixed P/F", TESTS, world=False, level="UG")
