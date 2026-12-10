"""UG academic rules end to end over HTTP on a DISPOSABLE loopback database (tests/sap_harness.py): attendance and the P outcome, F / AB, numerical grade points, the professional-year
GPA and the CGPA, supplementary (Revised) and Make-up gradesheets, the F limits, whole-year repetition, the confirmed mixed P/F case, the P-only repeat with the next batch,
progression blocking, academic history, the CoE conversion facility, the absence of alphabetical grades, and the isolation of PG/PhD. The world and the helpers of
tests/test_ug_workflow.py are reused. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.run_on_disposable tests.test_ug_academic_rules"""
from tests import test_ug_workflow as T      # builds / reuses the disposable database and the UG world helpers (must come first)
from tests import sap_harness as H

import uuid
from decimal import Decimal as D

from app.models.course import Course
from app.models.user import UserRole

W, api, uid = T.W, T.api, T.uid
PASS = dict(att=90, it=(30, 30, 30), pr=(20, 20), th=(60, 60))            # 20 + 40 + 24 = 84.00 -> grade point 8.400
FAIL = dict(att=90, it=(10, 10, 10), pr=(20, 20), th=(10, 10))            # theory 10.667 / 60: fails
P = dict(att=50, it=(30, 30, 30), pr=(20, 20), th=None)                    # attendance below the bar: the marks typed are ignored
AB = dict(att=90, absent="authorized")
ABS_UNAUTH = dict(att=90, absent="unauthorized")
CAL: dict = {}
S: dict = {}                                                                # sheets: (offering key, label) -> id


async def mk_course(key, th, pr):
    async with H.AsyncSessionLocal() as db:
        c = Course(course_number=f"ZZR{H.TAG}{key}", title=f"ZZTEST rules {key}", department_id=W["d1"], credit_theory=th, credit_practical=pr, course_type="both", program_level="UG",
                   category="core", credit_type="credit")
        db.add(c)
        await db.commit()
        W["course"][key] = c.id


async def mk_off(key, cal, course, year):
    body = {"calendar_id": str(cal), "course_id": str(W["course"][course]), "department_id": str(W["d1"]), "professional_year": year, "ug_program_id": str(W["pa"]),
            "faculty_ids": [uid("fac1")], "leader_id": uid("fac1")}
    r = await api("POST", "/courses/offerings", "hod1", json=body)
    assert r.status_code == 201, r.text
    W["off"][key] = r.json()["id"]
    r = await api("PATCH", f"/courses/offerings/{W['off'][key]}/status?status=published", "hod1")
    assert r.status_code == 200, r.text
    return r.json()["enrolment"]


async def enrolled(off) -> set:
    return {r[0] for r in (await H.sql("select student_id from ams_student_enrollments where offering_id = :o and status = 'approved'", o=W["off"][off])).all()}


ALL = ["it1", "it2", "it3", "pr1", "pr2", "th1", "th2"]


def entry_body(key, spec, skip=()):
    e = {"student_id": uid(key), "attendance_percent": spec["att"]}
    if spec.get("absent"):
        e.update(is_absent=True, absent_type=spec["absent"])
    elif spec.get("it"):
        e["component_marks"] = {c: v for c, v in T.teacher_marks(spec["it"], spec["pr"]).items() if c not in skip}
    return e


async def run_sheet(off, rows: dict, *, gtype="new", practical_max=None, practical_pass=None, student_ids=None, expect=201, repeat=None):
    """create -> fill -> submit -> HOD -> Incharge -> CoE theory marks -> CoE finalise. Returns the sheet id. `rows`: student key -> spec (every student on the sheet)."""
    body = {"offering_id": W["off"][off], "gradesheet_type": gtype}
    if practical_max is not None:
        body["ug_practical_max"] = practical_max
    if practical_pass is not None:
        body["ug_practical_pass_marks"] = practical_pass
    if student_ids is not None:
        body["student_ids"] = [uid(k) for k in student_ids]
    if gtype == "revised":          # a supplementary repeats only what was chosen; by default these older tests repeat every component
        body["ug_repeat_components"] = {uid(k): (repeat or {}).get(k, ALL) for k in rows}
    elif repeat:
        body["ug_repeat_components"] = {uid(k): v for k, v in repeat.items()}
    r = await api("POST", "/grading/sheets", "fac1", json=body)
    if expect != 201:
        assert r.status_code == expect, r.text
        return r
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    d = await T.sheet_detail(sid, "fac1")
    assert {e["student_id"] for e in d["entries"]} == {uid(k) for k in rows}, ("the sheet covers", [e["student_name"] for e in d["entries"]], list(rows))
    carried = {e["student_id"]: set(e.get("carried_components") or []) for e in d["entries"]}
    r = await api("PUT", f"/grading/sheets/{sid}/entries", "fac1", json={"entries": [entry_body(k, v, carried[uid(k)]) for k, v in rows.items()]})
    assert r.status_code == 200, r.text
    r = await api("POST", f"/grading/sheets/{sid}/submit", "fac1")
    assert r.status_code == 200 and r.json()["status"] == "hod_pending", r.text
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "hod1")).status_code == 200
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "incv")).status_code == 200
    th = [{"student_id": uid(k), **{c: x for c, x in zip(("th1", "th2"), v["th"]) if c not in carried[uid(k)]}} for k, v in rows.items() if v.get("th")]
    if th:
        assert (await api("PUT", f"/ug/gradesheets/{sid}/theory-marks", "coe", json={"entries": th})).status_code == 200
    r = await api("POST", f"/grading/sheets/{sid}/approve", "coe")
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text
    return sid


async def outcome(sheet, student):
    row = (await H.sql("select o.status, o.percent, o.grade_point, o.total_100 from ams_ug_entry_outcomes o join ams_grade_entries e on e.id = o.entry_id where e.sheet_id = :s and e.student_id = :u",
                       s=sheet, u=W["u"][student])).first()
    return tuple(row) if row else None


async def progress(student):
    r = await api("GET", f"/ug/students/{uid(student)}/progress", "coe")
    assert r.status_code == 200, r.text
    return r.json()


async def compile_(student_keys, cal, year):
    r = await api("POST", "/ug/results/coe/compile", "coe", json={"calendar_id": str(cal), "program_id": str(W["pa"]), "professional_year": year, "student_ids": [uid(k) for k in student_keys]})
    assert r.status_code == 200, r.text
    return r.json()


def matrix(default, special):
    return lambda stu, course: special.get((stu, course), default)


# ── world ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

Y1 = ("x", "y", "z", "g1", "ab1", "ab2", "pb1", "pb2")                      # 1st Professional, academic year 1
Y2 = ("w1", "w2", "f2")                                                    # 2nd Professional
YEAR1_COURSES = {"r1": (2, 1), "r2": (1, 0), "r3": (2, 0), "r4": (1, 1), "r5": (1, 0)}      # credits 3 / 1 / 2 / 2 / 1
YEAR2_COURSES = {"q1": (2, 1), "q2": (2, 0), "q3": (1, 0)}                                 # credits 3 / 2 / 1


async def t_world():
    await T.t_a_world()
    CAL[1], CAL[2] = W["cal"], await H.new_calendar("ug_rules2", 2100)
    for k, (th, pr) in {**YEAR1_COURSES, **YEAR2_COURSES, "u3": (2, 1)}.items():
        await mk_course(k, th, pr)
    for k in (*Y1, *Y2, "n1", "u3a", "u3b"):
        await T.mk(k, UserRole.STUDENT, W["d1"], W["pa"])
    for k in Y1:
        assert (await api("PUT", f"/ug/students/{uid(k)}/professional-year", "adm", json={"professional_year": 1})).status_code == 200
    for k in Y2:
        assert (await api("PUT", f"/ug/students/{uid(k)}/professional-year", "adm", json={"professional_year": 2})).status_code == 200
    for k in YEAR1_COURSES:
        assert (await mk_off(f"{k}@1", CAL[1], k, 1))["eligible"] == len(Y1)
    for k in YEAR2_COURSES:
        assert (await mk_off(f"{k}@1", CAL[1], k, 2))["eligible"] == len(Y2)


# ── 1st Professional, first academic year ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

SPECIAL = {
    # g1: every course passes with different marks (grade points 9.733, 8.400, 8.470, 7.000, 8.000)
    ("g1", "r1"): dict(att=95, it=(29, 29, 0), pr=(20, 20), th=(95, 95)), ("g1", "r2"): PASS, ("g1", "r3"): dict(att=95, it=(30, 30, 0), pr=(20, 20), th=(61.3, 62.2)),
    ("g1", "r4"): dict(att=95, it=(30, 30, 0), pr=(20, 20), th=(25, 25)), ("g1", "r5"): dict(att=95, it=(30, 30, 0), pr=(20, 20), th=(50, 50)),
    # x and y: P in r1 (attendance), F in r2 r3 r4 (3 = the 1st-year limit), r5 passes
    ("x", "r1"): P, ("x", "r2"): FAIL, ("x", "r3"): FAIL, ("x", "r4"): FAIL, ("y", "r1"): P, ("y", "r2"): FAIL, ("y", "r3"): FAIL, ("y", "r4"): FAIL,
    # z: 4 F (r1-r4) - above the limit of 3
    ("z", "r1"): FAIL, ("z", "r2"): FAIL, ("z", "r3"): FAIL, ("z", "r4"): FAIL,
    # authorised absence in r1
    ("ab1", "r1"): AB, ("ab2", "r1"): AB,
    # the attendance boundary: 60 -> P, 60.01 -> not P
    ("pb1", "r5"): dict(PASS, att=60), ("pb2", "r5"): dict(PASS, att=60.01),
}


def spec_for(stu, course):
    return SPECIAL.get((stu, course), PASS)


async def t_year1_gradesheets_p_f_ab_grade_points_and_the_attendance_boundary():
    for c in YEAR1_COURSES:
        S[(c, "new")] = await run_sheet(f"{c}@1", {k: spec_for(k, c) for k in Y1})
    assert await outcome(S[("r1", "new")], "g1") == ("pass", D("97.33"), D("9.733"), D("97.333333"))          # 19.333 + 40 + 38 -> 97.33 % -> 9.733 (truncated, not 9.733 rounded up)
    assert (await outcome(S[("r3", "new")], "g1"))[:3] == ("pass", D("84.70"), D("8.470"))
    assert (await outcome(S[("r4", "new")], "g1"))[:3] == ("pass", D("70.00"), D("7.000"))
    assert await outcome(S[("r1", "new")], "pb1") is not None and (await outcome(S[("r5", "new")], "pb1"))[:3] == ("P", None, None)      # 60% attendance = P: no marks, no grade point
    assert (await outcome(S[("r5", "new")], "pb2"))[:3] == ("pass", D("84.00"), D("8.400")), "more than 60% is not P"
    assert await outcome(S[("r1", "new")], "x") == ("P", None, None, None), "marks typed for a P student are ignored"
    f = await outcome(S[("r2", "new")], "x")
    assert f[0] == "F" and f[2] == D("0") and f[1] == D("50.67"), f                                           # percent shown, but the grade point of an F is 0 - never 5.067
    assert await outcome(S[("r1", "new")], "ab1") == ("AB", None, None, None)
    assert await H.scalar("select count(*) from ams_ug_entry_outcomes where status = 'F' and grade_point > 0") == 0


async def t_no_alphabetical_grade_anywhere_in_ug():
    d = await T.sheet_detail(S[("r1", "new")], "coe")
    assert all(e["grade_letter"] is None for e in d["entries"]) and all(e["ug"]["status"] in ("pass", "F", "P", "AB") for e in d["entries"])
    ab = next(e for e in d["entries"] if e["student_id"] == uid("ab1"))
    assert ab["ug"]["status"] == "AB" and ab["grade_letter"] is None and ab["absent_type"] == "authorized" and ab["is_absent"]        # the AB marker is internal; the API shows a status, never a grade
    p = next(e for e in d["entries"] if e["student_id"] == uid("x"))
    assert p["ug"]["status"] == "P" and p["ug"]["grade_point"] is None and p["ug"]["total_100"] is None
    g = next(e for e in d["entries"] if e["student_id"] == uid("g1"))
    assert g["ug"]["grade_point"] == "9.733" and g["ug"]["percent"] == "97.33" and g["ug"]["practical_40"] == "40.000" and g["ug"]["theory_papers_40"] == "38.000"
    assert not [k for k in g if "letter" in k and g[k] is not None]
    assert await H.scalar("select count(*) from ams_grade_entries e join ams_grade_sheets s on s.id = e.sheet_id where s.scheme = 'ug' and e.grade_letter is not null and e.grade_letter <> 'AB'") == 0
    assert await H.scalar("select count(*) from ams_grade_entries e join ams_grade_sheets s on s.id = e.sheet_id where s.scheme = 'ug' and (e.grade_points is not null or e.marks_percent is not null)") == 0


async def t_attendance_is_required_and_entered_by_the_teacher_only():
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["r1@1"]})
    assert r.status_code == 409, r.text                                                                           # everybody is covered by the first New sheet
    assert (await api("PUT", f"/grading/sheets/{S[('r1', 'new')]}/entries", "fac2", json={"entries": []})).status_code in (403, 404)
    assert (await api("PUT", f"/grading/sheets/{S[('r1', 'new')]}/entries", "fac1", json={"entries": []})).status_code == 409        # locked after finalisation


async def t_year1_state_and_progression_for_the_mixed_case_and_the_f_limit():
    x = await progress("x")
    assert x["outcome"] == "withheld" and x["progression_allowed"] is False and x["f_count"] == 3 and x["f_limit"] == 3
    assert sorted((o["kind"], o["course_number"][-2:]) for o in x["owed"]) == [("repeat_course", "r1"), ("supplementary", "r2"), ("supplementary", "r3"), ("supplementary", "r4")]
    z = await progress("z")
    assert z["outcome"] == "repeat_year" and z["f_count"] == 4 and [o["kind"] for o in z["owed"]] == ["repeat_year"]
    ab = await progress("ab1")
    assert ab["outcome"] == "withheld" and [o["kind"] for o in ab["owed"]] == ["make_up"] and ab["f_count"] == 0, "AB is not an F"
    assert (await progress("g1"))["outcome"] == "pass"
    for who in ("x", "z", "ab1"):                                                                                  # progression is blocked while anything is owed
        r = await api("PUT", f"/ug/students/{uid(who)}/professional-year", "adm", json={"professional_year": 2})
        assert r.status_code == 409 and "not cleared" in r.json()["detail"], (who, r.text)
        assert await H.scalar("select professional_year from ams_ug_year_assignments where student_id = :u", u=W["u"][who]) == 1
    assert (await api("GET", f"/ug/students/{uid('x')}/progress", "fac1")).status_code == 403
    assert (await api("GET", f"/ug/students/{uid('x')}/progress", "incf")).status_code == 404                  # another faculty's Incharge


async def t_year1_compile_and_publish_the_first_attempt():
    out = await compile_(Y1, CAL[1], 1)
    assert not out["errors"], out
    by = {c["student_id"]: c for c in out["compiled"]}
    assert {k: by[uid(k)]["outcome"] for k in Y1} == {"x": "withheld", "y": "withheld", "z": "repeat_year", "g1": "pass", "ab1": "withheld", "ab2": "withheld", "pb1": "withheld", "pb2": "pass"}
    W["res1"] = {k: by[uid(k)]["result_id"] for k in Y1}
    g = (await api("GET", f"/ug/results/{W['res1']['g1']}", "coe")).json()
    assert g["gpa"] == "8.504" and g["total_credits"] == 9 and g["cgpa"] is None and g["owed"] == []          # (9.733x3 + 8.4x1 + 8.47x2 + 7x2 + 8x1) / 9 = 8.50433 -> truncated 8.504; no CGPA in the 1st year
    assert await H.scalar("select gpa from ams_ug_year_results where id = :r", r=W["res1"]["g1"]) == D("8.504333")        # full precision stored
    assert [c["grade_point"] for c in g["courses"]] == ["9.733", "8.400", "8.470", "7.000", "8.000"]
    x = (await api("GET", f"/ug/results/{W['res1']['x']}", "coe")).json()
    assert x["gpa"] is None and x["outcome"] == "withheld" and {o["kind"] for o in x["owed"]} == {"repeat_course", "supplementary"}
    assert {c["course_number"][-2:]: (c["status"], c["grade_point"]) for c in x["courses"]} == {"r1": ("P", None), "r2": ("F", "0.000"), "r3": ("F", "0.000"), "r4": ("F", "0.000"), "r5": ("pass", "8.400")}
    await T.moderate(CAL[1], W["pa"], 1)          # mandatory moderation (zero grace) -> recompile -> publish
    await compile_(Y1, CAL[1], 1)
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": list(W["res1"].values())})
    assert len(r.json()["published"]) == 8, r.text


# ── supplementary / make-up ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_revised_gradesheets_are_the_supplementary_examination_of_f_courses_within_the_limit():
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["r2@1"], "gradesheet_type": "repeat"})
    assert r.status_code == 400                                                                                    # no PG-style Repeat in UG
    # z exceeded the limit: the supplementary examination is refused; x and y are eligible for r2; nobody for r1 (the P course is not an F)
    assert (await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["r2@1"], "gradesheet_type": "revised", "student_ids": [uid("z")]})).status_code == 400
    assert (await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["r1@1"], "gradesheet_type": "revised"})).status_code == 400
    assert (await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["r1@1"], "gradesheet_type": "make_up", "student_ids": [uid("x")]})).status_code == 400      # P is not AB
    S[("r2", "revised")] = await run_sheet("r2@1", {"x": PASS, "y": PASS}, gtype="revised")
    S[("r3", "revised")] = await run_sheet("r3@1", {"x": PASS, "y": PASS}, gtype="revised")
    # the supplementary examination of r4: y passes, x fails -> the whole year is repeated (and the P course with it)
    S[("r4", "revised")] = await run_sheet("r4@1", {"x": FAIL, "y": PASS}, gtype="revised")
    assert (await outcome(S[("r4", "revised")], "x"))[0] == "F" and (await outcome(S[("r2", "revised")], "x"))[:3] == ("pass", D("84.00"), D("8.400"))
    x, y = await progress("x"), await progress("y")
    assert x["outcome"] == "repeat_year" and not x["progression_allowed"] and {o["kind"] for o in x["owed"]} == {"repeat_year", "repeat_course"}, x
    assert y["outcome"] == "withheld" and [o["kind"] for o in y["owed"]] == ["repeat_course"] and y["f_count"] == 0, y      # supplementaries passed: only the P course remains
    assert (await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["r4@1"], "gradesheet_type": "revised"})).status_code == 400   # no second supplementary: the year is repeated
    # history: the original F entries are untouched next to the revised ones
    assert [h["status"] for h in x["history"] if h["course_number"].endswith("r4")] == ["F", "F"] and [h["gradesheet_type"] for h in x["history"] if h["course_number"].endswith("r4")] == ["new", "revised"]
    assert (await outcome(S[("r2", "new")], "x"))[0] == "F" and await H.scalar("select count(*) from ams_grade_sheets where offering_id = :o", o=W["off"]["r2@1"]) == 2


async def t_make_up_gradesheets_for_ab_and_a_failed_make_up_becomes_f():
    assert (await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["r1@1"], "gradesheet_type": "make_up", "student_ids": [uid("g1")]})).status_code == 400
    sid = await run_sheet("r1@1", {"ab1": PASS, "ab2": FAIL}, gtype="make_up")                                      # exactly the two AB students
    S[("r1", "make_up")] = sid
    assert (await outcome(sid, "ab1"))[:3] == ("pass", D("84.00"), D("8.400")) and (await outcome(sid, "ab2"))[0] == "F"
    ab1, ab2 = await progress("ab1"), await progress("ab2")
    assert ab1["outcome"] == "pass" and ab1["progression_allowed"] and ab1["owed"] == []
    assert ab2["outcome"] == "withheld" and [o["kind"] for o in ab2["owed"]] == ["supplementary"] and ab2["f_count"] == 1, "the failed make-up is an F: within the limit -> supplementary"
    assert [(h["gradesheet_type"], h["status"]) for h in ab2["history"] if h["course_number"].endswith("r1")] == [("new", "AB"), ("make_up", "F")]
    sid = await run_sheet("r1@1", {"ab2": PASS}, gtype="revised")
    assert (await progress("ab2"))["outcome"] == "pass"
    assert (await api("PUT", f"/ug/students/{uid('ab2')}/professional-year", "adm", json={"professional_year": 2})).status_code == 200           # progression is allowed once cleared


async def t_results_are_recompiled_with_history_and_never_overwritten():
    out = await compile_(("x", "y", "ab2"), CAL[1], 1)
    by = {c["student_id"]: c for c in out["compiled"]}
    # version 1 = the initial compilation, version 2 = the recompilation after moderation (published), version 3 = this one
    assert by[uid("x")]["outcome"] == "repeat_year" and by[uid("y")]["outcome"] == "withheld" and by[uid("ab2")]["outcome"] == "pass" and all(c["version"] == 3 for c in out["compiled"])
    assert await H.scalar("select count(*) from ams_ug_year_result_versions where result_id = :r and version = 2 and outcome = 'withheld' and status = 'published'", r=W["res1"]["x"]) == 1
    full = (await api("GET", f"/ug/results/{W['res1']['x']}", "coe")).json()
    assert full["status"] == "compiled" and full["version"] == 3 and [v["version"] for v in full["versions"]] == [1, 2] and len(full["versions"][1]["courses"]) == 5
    r2 = [c for c in full["courses"] if c["course_number"].endswith("r2")][0]
    assert r2["status"] == "pass" and r2["attempt_kind"] == "revised" and r2["grade_point"] == "8.400"                  # the latest approved result controls
    v1 = [c for c in full["versions"][1]["courses"] if c["course_number"].endswith("r2")][0]
    assert v1["status"] == "F", "version 1 still shows the original F"
    assert (await api("POST", "/ug/results/coe/compile", "coe", json={"calendar_id": str(CAL[1]), "program_id": str(W["pa"]), "professional_year": 1, "student_ids": [uid("g1")]})).json()["errors"][0]["detail"].startswith("This result is already published")


# ── the next batch: P-only repeat, whole-year repeat ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_the_next_batch_enrols_the_p_student_in_the_p_course_only_and_the_year_repeater_in_everything():
    assert (await api("PUT", f"/ug/students/{uid('n1')}/professional-year", "adm", json={"professional_year": 1})).status_code == 200
    for c in YEAR1_COURSES:
        await mk_off(f"{c}@2", CAL[2], c, 1)
    assert await enrolled("r1@2") == {W["u"][k] for k in ("x", "y", "z", "n1")}, "y repeats only r1; x and z repeat the whole year; n1 is the new batch"
    for c in ("r2", "r3", "r4"):
        assert await enrolled(f"{c}@2") == {W["u"][k] for k in ("x", "z", "n1")}, c                                  # y is NOT enrolled in the courses it did not fail
    assert await enrolled("r5@2") == {W["u"][k] for k in ("x", "z", "n1", "pb1")}, "pb1 had P (attendance 60%) in r5: it repeats r5 only"
    assert await H.scalar("select count(*) from ams_student_enrollments where student_id = :u and offering_id = any(:o)", u=W["u"]["ab1"], o=[uuid.UUID(W["off"][f"{c}@2"]) for c in YEAR1_COURSES]) == 0
    assert await H.scalar("select count(*) from ams_student_enrollments where student_id = :u and offering_id = any(:o)", u=W["u"]["g1"], o=[uuid.UUID(W["off"][f"{c}@2"]) for c in YEAR1_COURSES]) == 0


async def t_the_p_course_is_repeated_in_full_and_clears_the_obligation_without_repeating_the_year():
    for c in ("r1",):
        S[(c, "new@2")] = await run_sheet(f"{c}@2", {k: PASS for k in ("x", "y", "z", "n1")})
    for c in ("r2", "r3", "r4"):
        S[(c, "new@2")] = await run_sheet(f"{c}@2", {k: PASS for k in ("x", "z", "n1")})
    S[("r5", "new@2")] = await run_sheet("r5@2", {k: PASS for k in ("x", "z", "n1", "pb1")})
    out = await compile_(("y", "x", "z", "n1", "pb1"), CAL[2], 1)
    assert not out["errors"], out
    by = {c["student_id"]: c for c in out["compiled"]}
    assert all(by[uid(k)]["outcome"] == "pass" for k in ("y", "x", "z", "n1", "pb1")), by
    y = (await api("GET", f"/ug/results/{by[uid('y')]['result_id']}", "coe")).json()
    kinds = {c["course_number"][-2:]: (c["attempt_no"], c["attempt_kind"], c["academic_year"]) for c in y["courses"]}
    assert kinds["r1"][0] == 2 and kinds["r1"][1] == "new" and all(v[0] == 1 for k, v in kinds.items() if k != "r1"), kinds         # only the P course has a second attempt
    assert kinds["r2"][1] == "revised" and kinds["r2"][2] != kinds["r1"][2]                                        # r2 is the cal-1 supplementary, r1 the cal-2 repeat
    assert y["gpa"] is not None and len(y["courses"]) == 5
    x = (await api("GET", f"/ug/results/{by[uid('x')]['result_id']}", "coe")).json()
    assert all(c["attempt_no"] == 2 and c["attempt_kind"] == "new" for c in x["courses"]), "the repeated year is a fresh chain: all five courses, second attempt"
    # history: the original attempts and the failed year stay
    assert await H.scalar("select count(*) from ams_ug_entry_outcomes o join ams_grade_entries e on e.id = o.entry_id where e.student_id = :u and o.status = 'P'", u=W["u"]["y"]) == 1
    assert await H.scalar("select outcome from ams_ug_year_results where id = :r", r=W["res1"]["y"]) == "withheld", "the first academic year's result stays as it was"
    assert await H.scalar("select count(*) from ams_ug_year_results where student_id = :u and professional_year = 1", u=W["u"]["y"]) == 2
    assert (await progress("y"))["outcome"] == "pass"
    assert (await api("PUT", f"/ug/students/{uid('y')}/professional-year", "adm", json={"professional_year": 2})).status_code == 200                # progression now allowed


# ── 2nd Professional: the limit of 2, AB, and the GPA / CGPA ─────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_year2_limit_of_two_ab_not_counted_and_a_failed_make_up_repeats_the_year():
    Q = {("w1", "q1"): FAIL, ("w1", "q2"): FAIL, ("w1", "q3"): AB, ("w2", "q1"): FAIL, ("w2", "q3"): AB, ("f2", "q1"): FAIL, ("f2", "q2"): FAIL, ("f2", "q3"): FAIL}
    for c in YEAR2_COURSES:
        S[(c, "new")] = await run_sheet(f"{c}@1", {k: Q.get((k, c), PASS) for k in (*Y2, "ab2", "y")})            # ab2 and y were promoted to the 2nd year and are enrolled automatically
    w1, w2, f2 = await progress("w1"), await progress("w2"), await progress("f2")
    assert w1["outcome"] == "withheld" and w1["f_count"] == 2 and w1["f_limit"] == 2 and {o["kind"] for o in w1["owed"]} == {"supplementary", "make_up"}, "2 F + 1 AB: AB is not counted"
    assert f2["outcome"] == "repeat_year" and f2["f_count"] == 3, "3 F in the 2nd year exceed the limit of 2"
    assert (await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["q1@1"], "gradesheet_type": "revised", "student_ids": [uid("f2")]})).status_code == 400
    S[("q3", "make_up")] = await run_sheet("q3@1", {"w1": FAIL, "w2": PASS}, gtype="make_up")
    w1 = await progress("w1")
    assert w1["outcome"] == "repeat_year" and w1["f_count"] == 3, "the failed make-up became the third F"
    assert [o["kind"] for o in (await progress("w2"))["owed"]] == ["supplementary"]
    S[("q1", "revised")] = await run_sheet("q1@1", {"w2": PASS}, gtype="revised")                                  # w1 is no longer eligible: the year is repeated
    w2 = await progress("w2")
    assert w2["outcome"] == "pass" and w2["progression_allowed"]
    out = await compile_(("w2", "w1", "f2"), CAL[1], 2)
    assert {c["student_id"]: c["outcome"] for c in out["compiled"]} == {uid("w2"): "pass", uid("w1"): "repeat_year", uid("f2"): "repeat_year"}


async def t_gpa_and_cgpa_across_professional_years_for_a_published_student():
    # g1 passed the 1st year (GPA 8.504333, published). Promoted to the 2nd; enrolled automatically in the published 2nd-year offerings; passes them
    assert (await api("PUT", f"/ug/students/{uid('g1')}/professional-year", "adm", json={"professional_year": 2})).status_code == 200
    for c in YEAR2_COURSES:
        assert uid("g1") in {str(x) for x in await enrolled(f"{c}@1")}
    G2 = {"q1": dict(att=90, it=(30, 30, 0), pr=(20, 20), th=(50, 50)), "q2": dict(att=90, it=(30, 30, 0), pr=(20, 20), th=(75, 75)), "q3": dict(att=90, it=(30, 30, 0), pr=(20, 20), th=(25, 25))}
    for c in YEAR2_COURSES:
        await run_sheet(f"{c}@1", {"g1": G2[c]})
    out = await compile_(("g1",), CAL[1], 2)
    assert out["compiled"][0]["outcome"] == "pass"
    rid = out["compiled"][0]["result_id"]
    d = (await api("GET", f"/ug/results/{rid}", "coe")).json()
    assert d["gpa"] == "8.166" and d["cgpa"] is None, "not yet published: the CGPA counts published year GPAs only"      # (8x3 + 9x2 + 7x1) / 6 = 8.1666
    await T.moderate(CAL[1], W["pa"], 2)
    await compile_(("g1",), CAL[1], 2)
    assert (await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": [rid]})).json()["published"] == [rid]
    mine = (await api("GET", "/ug/results/mine", "g1")).json()
    assert [(m["professional_year"], m["gpa"], m["cgpa"]) for m in mine] == [(1, "8.504", None), (2, "8.166", "8.335")], mine      # CGPA = (8.504333 + 8.166666) / 2 = 8.335499 -> 8.335
    assert all(c["grade_point"] and "grade_letter" not in c and c["status"] == "pass" for m in mine for c in m["courses"])
    assert mine[1]["progression_allowed"] is True
    assert (await api("GET", f"/ug/results/{rid}", "g1")).json()["cgpa"] == "8.335"
    other = (await api("GET", "/ug/results/mine", "z")).json()                                                   # z: 4 F in the 1st year, published as repeat_year
    assert [m["outcome"] for m in other] == ["repeat_year"] and other[0]["gpa"] is None and other[0]["cgpa"] is None and other[0]["courses"] is None and other[0]["owed"] is None, other
    assert other[0]["progression_allowed"] is False, "a result that is not passed shows no GPA and (default policy) no course detail"
    assert (await api("GET", "/ug/results/mine", "x")).json() == [], "x's result was recompiled after the supplementary failure: it is hidden again until the CoE republishes"


# ── practical pass marks and the CoE conversion facility ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_the_teacher_chooses_the_practical_maximum_and_pass_marks():
    for k in ("u3a", "u3b"):
        assert (await api("PUT", f"/ug/students/{uid(k)}/professional-year", "adm", json={"professional_year": 3})).status_code == 200
    await mk_off("u3@1", CAL[1], "u3", 3)
    for bad in (0, -1, 61):
        assert (await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["u3@1"], "ug_practical_max": 60, "ug_practical_pass_marks": bad})).status_code == 400, bad
    sid = await run_sheet("u3@1", {"u3a": dict(att=90, it=(30, 30, 30), pr=(35, 35), th=(100, 100)), "u3b": dict(att=90, it=(30, 30, 30), pr=(45, 45), th=(100, 100))}, practical_max=60, practical_pass=40)
    assert await H.scalar("select practical_pass_marks from ams_grade_sheets where id = :s", s=sid) == D("40.00")
    d = await T.sheet_detail(sid, "coe")
    assert d["ug"]["practical_max"] == {"pr1": 60, "pr2": 60} and d["ug"]["practical_pass_marks"] == 40 and d["ug"]["converted_max"]["pr1"] == 20
    a, b = await outcome(sid, "u3a"), await outcome(sid, "u3b")
    assert a[0] == "F" and a[2] == D("0"), "35/60 each = 23.333 / 40 < 26.667 (pass 40 of 60): F despite the theory marks"
    assert b[0] == "pass" and b[3] == D("90.000000"), b                                                            # 45/60 each = 30 / 40: pass; 20 + 30 + 40 = 90


async def t_attendance_is_entered_by_the_teacher_and_required_before_submission():
    for k in ("u4a", "u4b"):
        await T.mk(k, UserRole.STUDENT, W["d1"], W["pa"])
        assert (await api("PUT", f"/ug/students/{uid(k)}/professional-year", "adm", json={"professional_year": 4})).status_code == 200
    await mk_course("u4", 1, 1)
    await mk_off("u4@1", CAL[1], "u4", 4)
    sid = (await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["u4@1"]})).json()["id"]
    full = T.teacher_marks((30, 30, 30), (20, 20))
    for bad in (100.5, -1):
        assert (await api("PUT", f"/grading/sheets/{sid}/entries", "fac1", json={"entries": [{"student_id": uid("u4a"), "attendance_percent": bad}]})).status_code == 400, bad
    await api("PUT", f"/grading/sheets/{sid}/entries", "fac1", json={"entries": [{"student_id": uid("u4a"), "component_marks": full}, {"student_id": uid("u4b"), "attendance_percent": 40}]})
    r = await api("POST", f"/grading/sheets/{sid}/submit", "fac1")
    assert r.status_code == 400 and "Attendance" in r.json()["detail"] and "u4a" in r.json()["detail"] and "u4b" not in r.json()["detail"], r.text      # u4a has marks but no attendance; u4b (P) needs no marks
    d = await T.sheet_detail(sid, "fac1")
    b = next(e for e in d["entries"] if e["student_id"] == uid("u4b"))
    assert b["ug"]["status"] == "P" and b["complete"] is True and b["attendance_percent"] == 40
    await api("PUT", f"/grading/sheets/{sid}/entries", "fac1", json={"entries": [{"student_id": uid("u4a"), "attendance_percent": 61}]})
    assert (await api("POST", f"/grading/sheets/{sid}/submit", "fac1")).status_code == 200
    for who in ("fac2", "hod1", "coe"):
        assert (await api("PUT", f"/grading/sheets/{sid}/entries", who, json={"entries": [{"student_id": uid("u4a"), "attendance_percent": 10}]})).status_code in (403, 404), who     # no other role edits the attendance
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "hod1")).status_code == 200 and (await api("POST", f"/grading/sheets/{sid}/approve", "incv")).status_code == 200
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "coe")).status_code == 409, "u4a (not P, not absent) still needs the CoE's theory papers; u4b (P) does not"
    assert (await api("PUT", f"/ug/gradesheets/{sid}/theory-marks", "coe", json={"entries": [{"student_id": uid("u4a"), "th1": 80, "th2": 90}]})).status_code == 200
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "coe")).status_code == 200
    assert (await outcome(sid, "u4b"))[:3] == ("P", None, None) and (await outcome(sid, "u4a"))[0] == "pass"
    # no separate attendance approval workflow exists: the only stages are the gradesheet's own
    assert [s["stage_type"] for s in (await api("GET", f"/grading/sheets/{sid}/approvals", "fac1")).json()["cycles"][-1]["stages"]] == ["creator", "hod", "incharge", "coe"]


async def t_the_coe_conversion_facility():
    r = await api("POST", "/ug/convert", "coe", json={"code": "pr1", "raw": 40, "raw_max": 60})
    assert r.status_code == 200 and r.json()["converted"] == "13.333" and r.json()["converted_max"] == "20", r.text
    assert (await api("POST", "/ug/convert", "coe", json={"code": "it2", "raw": 20, "raw_max": 30})).json()["converted"] == "6.667"
    assert (await api("POST", "/ug/convert", "coe", json={"code": "th1", "raw": 57, "raw_max": 100})).json()["converted"] == "11.400"
    for bad in ({"code": "pr1", "raw": 61, "raw_max": 60}, {"code": "pr1", "raw": 1, "raw_max": 0}, {"code": "xx", "raw": 1, "raw_max": 2}):
        assert (await api("POST", "/ug/convert", "coe", json=bad)).status_code == 400, bad
    for who in ("fac1", "hod1", "incv", "adm", "s1"):
        assert (await api("POST", "/ug/convert", who, json={"code": "pr1", "raw": 1, "raw_max": 2})).status_code == 403, who
    c = (await api("GET", f"/ug/gradesheets/{S[('r1', 'new')]}/conversion", "coe")).json()
    g1 = next(e for e in c["entries"] if e["student_id"] == uid("g1"))
    assert g1["components"]["it1"] == {"raw": "29.00", "raw_max": "30.00", "converted": "9.667", "converted_max": "10"} and g1["components"]["th1"]["converted"] == "19.000"
    assert (await api("GET", f"/ug/gradesheets/{S[('r1', 'new')]}/conversion", "fac1")).status_code == 403


# ── isolation ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_pg_phd_results_registration_and_sap_are_untouched():
    assert await H.scalar("select count(*) from ams_student_semester_results where student_id in (select id from ams_users where program_id = :p)", p=W["pa"]) == 0
    assert await H.scalar("select count(*) from ams_sap_student_progression where student_id in (select id from ams_users where program_id = :p)", p=W["pa"]) == 0
    assert await H.scalar("select count(*) from ams_grade_sheets where scheme <> 'ug' and offering_id in (select id from ams_course_offerings where professional_year is not null)") == 0
    sems = (await api("GET", "/results/coe/semesters", "coe")).json()
    ug_sem = str(await H.scalar("select id from ams_semesters where calendar_id = :c and sem_type = 'ug'", c=CAL[1]))
    assert ug_sem not in {s["semester_id"] for s in sems}
    r = await api("POST", "/enrollment", "x", json={"offering_id": W["off"]["r1@1"]})
    assert r.status_code == 403, r.text                                                                           # a UG student cannot register for a course (see test_ug_workflow for the message)


TESTS = [
    ("world: courses with credits, year-1 / year-2 students, published offerings", t_world),
    ("1st Professional sheets: grade points (percent half-up, grade point truncated), P at 60% / not at 60.01, AB, F has grade point 0", t_year1_gradesheets_p_f_ab_grade_points_and_the_attendance_boundary),
    ("no alphabetical grade in any UG output", t_no_alphabetical_grade_anywhere_in_ug),
    ("attendance sheet rules: locked after finalisation, only the teacher edits", t_attendance_is_required_and_entered_by_the_teacher_only),
    ("mixed P + 3 F (confirmed case), F limit exceeded, AB not an F, progression blocked", t_year1_state_and_progression_for_the_mixed_case_and_the_f_limit),
    ("compile + publish the first attempt: GPA credit-weighted, F gives 0, withheld has no GPA", t_year1_compile_and_publish_the_first_attempt),
    ("Revised = supplementary of F courses within the limit; one failure repeats the year; no second supplementary", t_revised_gradesheets_are_the_supplementary_examination_of_f_courses_within_the_limit),
    ("Make-up for AB; a failed make-up becomes F and follows the F rules", t_make_up_gradesheets_for_ab_and_a_failed_make_up_becomes_f),
    ("recompile keeps every earlier version; the latest approved result controls", t_results_are_recompiled_with_history_and_never_overwritten),
    ("next batch: the P student joins only the P course; the year repeater joins everything", t_the_next_batch_enrols_the_p_student_in_the_p_course_only_and_the_year_repeater_in_everything),
    ("P course repeated in full clears the obligation; whole-year repeat is a fresh chain; history kept", t_the_p_course_is_repeated_in_full_and_clears_the_obligation_without_repeating_the_year),
    ("2nd Professional: limit 2, AB not counted, failed make-up repeats the year, supplementary clears", t_year2_limit_of_two_ab_not_counted_and_a_failed_make_up_repeats_the_year),
    ("GPA and CGPA across years (published only, simple average, 3 dp)", t_gpa_and_cgpa_across_professional_years_for_a_published_student),
    ("the teacher chooses the practical maximum and pass marks", t_the_teacher_chooses_the_practical_maximum_and_pass_marks),
    ("attendance: teacher-entered, validated, required before submission; a P entry needs no marks or theory; no extra approval", t_attendance_is_entered_by_the_teacher_and_required_before_submission),
    ("CoE conversion facility: prescribed maxima, 3 decimals, CoE only", t_the_coe_conversion_facility),
    ("PG/PhD results, registration and SAP are untouched", t_pg_phd_results_registration_and_sap_are_untouched),
]

if __name__ == "__main__":
    T.entry("UG academic rules", TESTS, world=False, level="UG")
