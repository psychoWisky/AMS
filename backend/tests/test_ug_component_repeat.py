"""UG supplementary (Revised) and Make-up gradesheets repeat ONLY the failed / missed assessment components (confirmed by AVFU): the marks of every other component are retained from the
earlier approved attempt, the original entry and its approvals stay untouched, and the result is computed from the combined marks. Also: the P-versus-absence overlap is pending (AVFU)
and blocked, while ordinary P, AB and F work. Over HTTP on a DISPOSABLE loopback database; the world and helpers of test_ug_academic_rules / test_ug_workflow are reused. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.run_on_disposable tests.test_ug_component_repeat"""
from tests import test_ug_workflow as T      # builds / reuses the disposable database and the UG world helpers (must come first)
from tests import test_ug_academic_rules as M
from tests import sap_harness as H

from decimal import Decimal as D

from app.models.user import UserRole

W, api, uid = T.W, T.api, T.uid
THF = dict(att=90, it=(30, 30, 30), pr=(20, 20), th=(10, 10))     # internal 20, practical 40, papers 2 + 2 -> theory 24 / 60: fails on theory alone
P50 = dict(att=50, it=(30, 30, 30), pr=(20, 20), th=None)
S = {}
STU = ("ks1", "ks2", "ks3", "ks4", "km", "kp1", "kp2")
COURSES = {"z1": (2, 1), "z2": (1, 0), "z3": (2, 0), "z4": (1, 1), "z5": (1, 0)}


async def marks_of(sheet, student):
    """component code -> (mark, carried-from entry id) of the entry of `student` on `sheet`."""
    rows = (await H.sql("select c.code, m.marks, m.carried_from_entry_id from ams_grade_entry_marks m join ams_grade_entries e on e.id = m.entry_id join ams_gradesheet_components c on c.id = m.component_id "
                        "where e.sheet_id = :s and e.student_id = :u", s=sheet, u=W["u"][student])).all()
    return {r[0]: (r[1], r[2]) for r in rows}


async def entry_id(sheet, student):
    return await H.scalar("select id from ams_grade_entries where sheet_id = :s and student_id = :u", s=sheet, u=W["u"][student])


async def history(student, course):
    r = await api("GET", f"/ug/students/{uid(student)}/progress", "coe")
    assert r.status_code == 200, r.text
    return r.json(), [(h["gradesheet_type"], h["status"]) for h in r.json()["history"] if h["course_number"].endswith(course)]


async def drive(sheet, teacher_entries, th):
    """fill (teacher components) -> submit -> HOD -> Incharge -> CoE theory marks -> CoE finalise."""
    if teacher_entries:
        r = await api("PUT", f"/grading/sheets/{sheet}/entries", "fac1", json={"entries": teacher_entries})
        assert r.status_code == 200, r.text
    r = await api("POST", f"/grading/sheets/{sheet}/submit", "fac1")
    assert r.status_code == 200 and r.json()["status"] == "hod_pending", r.text
    assert (await api("POST", f"/grading/sheets/{sheet}/approve", "hod1")).status_code == 200
    assert (await api("POST", f"/grading/sheets/{sheet}/approve", "incv")).status_code == 200
    if th:
        r = await api("PUT", f"/ug/gradesheets/{sheet}/theory-marks", "coe", json={"entries": th})
        assert r.status_code == 200, r.text
    r = await api("POST", f"/grading/sheets/{sheet}/approve", "coe")
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text


async def t_world():
    await T.t_a_world()
    for k, (th, pr) in COURSES.items():
        await M.mk_course(k, th, pr)
    for k in STU:
        await T.mk(k, UserRole.STUDENT, W["d1"], W["pa"])
        assert (await api("PUT", f"/ug/students/{uid(k)}/professional-year", "adm", json={"professional_year": 1})).status_code == 200
    for k in COURSES:
        assert (await M.mk_off(f"{k}@1", W["cal"], k, 1))["eligible"] == len(STU)


async def t_original_attempts_theory_failures_and_partly_missed_courses():
    # c1: five students on one New sheet; s1 and s2 fail on theory alone, m is below the attendance bar (P)
    S["z1"] = await M.run_sheet("z1@1", {"ks1": THF, "ks2": THF, "km": P50, "kp1": M.PASS, "kp2": M.PASS}, student_ids=["ks1", "ks2", "km", "kp1", "kp2"])
    # s3 / s4: authorised absence from Practical 1 only - the marks of everything else were entered (the CoE entered the theory papers for them too)
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["z1@1"], "student_ids": [uid("ks3"), uid("ks4")]})
    assert r.status_code == 201, r.text
    S["z1b"] = r.json()["id"]
    ents = [{"student_id": uid("ks3"), "attendance_percent": 90, "is_absent": True, "absent_type": "authorized", "component_marks": {"it1": 30, "it2": 30, "it3": 30, "pr2": 20}},
            {"student_id": uid("ks4"), "attendance_percent": 90, "is_absent": True, "absent_type": "authorized", "component_marks": {"it1": 30, "it2": 30, "it3": 30, "pr2": 2}}]
    await drive(S["z1b"], ents, [{"student_id": uid("ks3"), "th1": 60, "th2": 60}, {"student_id": uid("ks4"), "th1": 60, "th2": 60}])
    assert (await M.outcome(S["z1"], "ks1"))[0] == "F" and (await M.outcome(S["z1"], "ks1"))[3] == D("64.000000")          # 20 + 4 + 40
    assert (await M.outcome(S["z1"], "km"))[0] == "P" and (await M.outcome(S["z1b"], "ks3"))[0] == "AB" and (await M.outcome(S["z1b"], "ks4"))[0] == "AB"
    for c in ("z2", "z3", "z4"):                      # m fails these on theory too (3 F = the 1st-year limit), the rest pass
        S[c] = await M.run_sheet(f"{c}@1", {k: (THF if k == "km" else M.PASS) for k in STU})
    st = (await history("km", "z1"))[0]
    assert st["outcome"] == "withheld" and st["f_count"] == 3 and {o["kind"] for o in st["owed"]} == {"repeat_course", "supplementary"}, st      # the confirmed mixed case


async def t_the_repeat_selection_is_validated():
    base = {"offering_id": W["off"]["z1@1"], "gradesheet_type": "revised", "student_ids": [uid("ks1")]}
    r = await api("POST", "/grading/sheets", "fac1", json=base)
    assert r.status_code == 400 and "only those are repeated" in r.text, r.text                                            # a supplementary never defaults to "everything"
    assert (await api("POST", "/grading/sheets", "fac1", json={**base, "ug_repeat_components": {uid("ks1"): ["th9"]}})).status_code == 400
    assert (await api("POST", "/grading/sheets", "fac1", json={**base, "ug_repeat_components": {uid("ks1"): []}})).status_code == 400
    mk = {"offering_id": W["off"]["z1@1"], "gradesheet_type": "make_up", "student_ids": [uid("ks4")]}
    r = await api("POST", "/grading/sheets", "fac1", json={**mk, "ug_repeat_components": {uid("ks4"): ["th1"]}})
    assert r.status_code == 400 and "Practical 1" in r.text and "must be repeated" in r.text, r.text                        # a missed component cannot be left out
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["z1@1"], "gradesheet_type": "new", "student_ids": [uid("kp2")], "ug_repeat_components": {uid("kp2"): ["th1"]}})
    assert r.status_code == 400, r.text                                                                                   # component repetition is for Revised / Make-up only
    assert (await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["z1@1"], "gradesheet_type": "make_up", "student_ids": [uid("km")]})).status_code == 400    # P is not a make-up


async def t_make_up_repeats_only_the_missed_component_and_keeps_the_rest():
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["z1@1"], "gradesheet_type": "make_up"})       # nothing chosen: exactly the missed component
    assert r.status_code == 201, r.text
    S["mk"] = r.json()["id"]
    d = await T.sheet_detail(S["mk"], "fac1")
    assert {e["student_id"] for e in d["entries"]} == {uid("ks3"), uid("ks4")}
    for e in d["entries"]:
        assert e["carried_components"] == ["it1", "it2", "it3", "pr2", "th1", "th2"] and e["component_marks"]["th1"] == 60 and e["attendance_percent"] == 90, e
        assert e["ug"]["status"] == "pending" and e["complete"] is False
    s3 = await marks_of(S["mk"], "ks3")
    orig = await entry_id(S["z1b"], "ks3")
    assert s3["pr1"] == (None, None) and all(s3[c][1] == orig for c in ("it1", "it2", "it3", "pr2", "th1", "th2")), "retained marks point at the entry where they were earned"
    assert s3["it1"][0] == D("30.00") and s3["pr2"][0] == D("20.00")
    # a retained mark cannot be edited, neither by the teacher nor by the CoE
    r = await api("PUT", f"/grading/sheets/{S['mk']}/entries", "fac1", json={"entries": [{"student_id": uid("ks3"), "component_marks": {"it1": 5}}]})
    assert r.status_code == 400 and "retained" in r.text, r.text
    ents = [{"student_id": uid("ks3"), "component_marks": {"pr1": 20}}, {"student_id": uid("ks4"), "component_marks": {"pr1": 3}}]
    r = await api("PUT", f"/grading/sheets/{S['mk']}/entries", "fac1", json={"entries": ents})
    assert r.status_code == 200, r.text
    assert (await api("POST", f"/grading/sheets/{S['mk']}/submit", "fac1")).status_code == 200
    assert (await api("POST", f"/grading/sheets/{S['mk']}/approve", "hod1")).status_code == 200
    assert (await api("POST", f"/grading/sheets/{S['mk']}/approve", "incv")).status_code == 200
    r = await api("PUT", f"/ug/gradesheets/{S['mk']}/theory-marks", "coe", json={"entries": [{"student_id": uid("ks3"), "th1": 1}]})
    assert r.status_code == 400 and "retained" in r.text, r.text
    r = await api("POST", f"/grading/sheets/{S['mk']}/approve", "coe")
    assert r.status_code == 200, r.text                                                                                    # no theory had to be re-entered
    # the result combines the new Practical 1 with the retained marks: 20 + 40 + 24 = 84.00; s4: practical 3 + 2 = 5 < 20 fails -> F
    assert await M.outcome(S["mk"], "ks3") == ("pass", D("84.00"), D("8.400"), D("84.000000"))
    f = await M.outcome(S["mk"], "ks4")
    assert f[0] == "F" and f[2] == D("0"), f                                                                               # a failed make-up becomes F (grade point 0)
    # the ORIGINAL attempts, their marks and approvals are untouched
    assert (await M.outcome(S["z1b"], "ks3"))[0] == "AB" and "pr1" not in await marks_of(S["z1b"], "ks3")
    assert await H.scalar("select status from ams_grade_sheets where id = :i", i=S["z1b"]) == "approved"
    assert (await history("ks3", "z1"))[1] == [("new", "AB"), ("make_up", "pass")] and (await history("ks4", "z1"))[1] == [("new", "AB"), ("make_up", "F")]
    st = (await history("ks4", "z1"))[0]
    assert st["outcome"] == "withheld" and {o["kind"] for o in st["owed"]} == {"supplementary"} and st["f_count"] == 1, st        # failed make-up follows the F rules
    assert (await history("ks3", "z1"))[0]["outcome"] == "pass"


async def t_revised_repeats_only_the_chosen_components_and_the_result_is_combined():
    rep = {"ks1": ["th2"], "ks2": ["th2"], "ks4": ["pr1", "pr2"]}
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["z1@1"], "gradesheet_type": "revised", "ug_repeat_components": {uid(k): v for k, v in rep.items()}})
    assert r.status_code == 201, r.text
    S["rv"] = r.json()["id"]
    d = await T.sheet_detail(S["rv"], "fac1")
    by = {e["student_id"]: e for e in d["entries"]}
    assert set(by) == {uid("ks1"), uid("ks2"), uid("ks4")}, "m is P (not a supplementary); s3 passed"
    assert by[uid("ks1")]["carried_components"] == ["it1", "it2", "it3", "pr1", "pr2", "th1"] and by[uid("ks1")]["component_marks"]["th2"] is None
    assert by[uid("ks4")]["carried_components"] == ["it1", "it2", "it3", "th1", "th2"]
    s1 = await marks_of(S["rv"], "ks1")
    assert s1["th1"] == (D("10.00"), await entry_id(S["z1"], "ks1")) and s1["th2"] == (None, None)
    # s4's retained marks trace back through the make-up to the ORIGINAL entry (which is where they were earned)
    assert (await marks_of(S["rv"], "ks4"))["th1"][1] == await entry_id(S["z1b"], "ks4")
    # the practical scale of the earlier sheet is kept (retained practical marks are raw marks of that sheet)
    assert await H.scalar("select practical_pass_marks from ams_grade_sheets where id = :i", i=S["rv"]) == await H.scalar("select practical_pass_marks from ams_grade_sheets where id = :i", i=S["z1"])
    await drive(S["rv"], [{"student_id": uid("ks4"), "component_marks": {"pr1": 20, "pr2": 20}}], [{"student_id": uid("ks1"), "th2": 100}, {"student_id": uid("ks2"), "th2": 20}])
    # s1: papers 2 (retained) + 20 (new) -> theory 42, practical 40 -> 82.00; NOT replaced by the new paper alone
    assert await M.outcome(S["rv"], "ks1") == ("pass", D("82.00"), D("8.200"), D("82.000000"))
    assert await M.outcome(S["rv"], "ks4") == ("pass", D("84.00"), D("8.400"), D("84.000000"))          # retained internal 20 + papers 24, new practicals 40
    # s2: the new paper is still weak -> theory 20 + 2 + 4 = 26 fails -> F on a supplementary -> the whole professional year is repeated
    assert (await M.outcome(S["rv"], "ks2"))[0] == "F"
    assert (await history("ks1", "z1"))[1] == [("new", "F"), ("revised", "pass")]
    assert (await M.outcome(S["z1"], "ks1"))[0] == "F" and (await M.outcome(S["z1"], "ks1"))[3] == D("64.000000"), "the original F attempt keeps its own marks"
    st2 = (await history("ks2", "z1"))[0]
    assert st2["outcome"] == "repeat_year" and "repeat_year" in {o["kind"] for o in st2["owed"]}, st2
    assert (await history("ks1", "z1"))[0]["outcome"] == "pass" and (await history("ks4", "z1"))[0]["outcome"] == "pass"


async def t_the_confirmed_mixed_case_with_component_level_supplementaries():
    for c in ("z2", "z3", "z4"):           # m: P in c1, F in c2-c4 (limit 3): supplementary on Theory Paper 2 only
        await M.run_sheet(f"{c}@1", {"km": dict(THF, th=(10, 100))}, gtype="revised", student_ids=["km"], repeat={"km": ["th2"]})
        assert (await M.outcome(S[c], "km"))[0] == "F"
    st = (await history("km", "z1"))[0]
    assert st["outcome"] == "withheld" and [o["kind"] for o in st["owed"]] == ["repeat_course"] and st["f_count"] == 0, st    # only the P-only repeat remains
    r = await api("PUT", f"/ug/students/{uid('km')}/professional-year", "adm", json={"professional_year": 2})
    assert r.status_code == 409, r.text                                                                                     # the student does not progress while P is uncleared
    assert (await history("km", "z2"))[1] == [("new", "F"), ("revised", "pass")]


async def t_the_p_and_absence_overlap_is_pending_and_blocked_while_ordinary_cases_work():
    from app.core import ug_calc
    assert ug_calc.P_ABSENCE_PRECEDENCE is None
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["z5@1"], "student_ids": [uid("kp1"), uid("kp2")]})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    put = lambda body: api("PUT", f"/grading/sheets/{sid}/entries", "fac1", json={"entries": [body]})      # noqa: E731
    assert (await put({"student_id": uid("kp1"), "attendance_percent": 55})).status_code == 200                # ordinary P
    assert (await put({"student_id": uid("kp2"), "attendance_percent": 90, "is_absent": True, "absent_type": "authorized"})).status_code == 200      # ordinary AB
    d = await T.sheet_detail(sid, "fac1")
    st = {e["student_id"]: e["ug"]["status"] for e in d["entries"]}
    assert st == {uid("kp1"): "P", uid("kp2"): "AB"}, st
    # the overlap (attendance 60% or below AND absent) is refused whichever order it is entered in, and nothing is saved
    r = await put({"student_id": uid("kp1"), "is_absent": True, "absent_type": "authorized"})
    assert r.status_code == 409 and "not confirmed" in r.text, r.text
    r = await put({"student_id": uid("kp2"), "attendance_percent": 60})
    assert r.status_code == 409, r.text
    assert (await H.scalar("select is_absent from ams_grade_entries where sheet_id = :s and student_id = :u", s=sid, u=W["u"]["kp1"])) is False
    assert (await H.scalar("select attendance_percent from ams_grade_entries where sheet_id = :s and student_id = :u", s=sid, u=W["u"]["kp2"])) == D("90.00")
    assert (await put({"student_id": uid("kp2"), "attendance_percent": 60.01})).status_code == 200            # 60.01 is not P: no overlap
    # data that is already in the overlap (the source facts are kept) is unresolved: no outcome, and the sheet cannot be submitted
    await H.sql("update ams_grade_entries set attendance_percent = 55, is_absent = true, grade_letter = 'AB' where sheet_id = :s and student_id = :u", s=sid, u=W["u"]["kp2"])
    d = await T.sheet_detail(sid, "fac1")
    e = next(x for x in d["entries"] if x["student_id"] == uid("kp2"))
    assert e["ug"]["status"] == "pending" and e["complete"] is False and e["attendance_percent"] == 55 and e["is_absent"] and e["absent_type"] == "authorized", e
    r = await api("POST", f"/grading/sheets/{sid}/submit", "fac1")
    assert r.status_code == 409 and "not decided yet" in r.text, r.text
    # one configuration point: once AVFU decides, the same data resolves with no other change
    old = ug_calc.P_ABSENCE_PRECEDENCE
    try:
        ug_calc.P_ABSENCE_PRECEDENCE = "absence"
        from app.core import ug as ugc
        assert ug_calc.entry_status(55, True, "authorized", None) == "AB"
    finally:
        ug_calc.P_ABSENCE_PRECEDENCE = old


async def t_pg_phd_and_sap_gradesheet_marks_are_untouched():
    assert await H.scalar("select count(*) from ams_grade_entry_marks m join ams_grade_entries e on e.id = m.entry_id join ams_grade_sheets s on s.id = e.sheet_id "
                          "where s.scheme <> 'ug' and m.carried_from_entry_id is not null") == 0
    assert await H.scalar("select count(*) from ams_grade_entry_marks m join ams_grade_entries e on e.id = m.entry_id join ams_grade_sheets s on s.id = e.sheet_id "
                          "where s.scheme = 'ug' and s.gradesheet_type = 'new' and m.carried_from_entry_id is not null") == 0, "a New sheet never carries marks"
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["z1@1"], "gradesheet_type": "new", "ug_repeat_components": {uid("kp2"): ["th1"]}})
    assert r.status_code == 400


TESTS = [
    ("world: year-1 students, five courses, published offerings", t_world),
    ("original attempts: theory-only failures, P, partly-missed courses (authorised absence), mixed P + F", t_original_attempts_theory_failures_and_partly_missed_courses),
    ("the repeat selection is validated (never 'everything' by default, missed components mandatory, unknown codes, New sheets)", t_the_repeat_selection_is_validated),
    ("Make-up repeats only the missed component; retained marks are copies with provenance; a failed make-up becomes F", t_make_up_repeats_only_the_missed_component_and_keeps_the_rest),
    ("Revised repeats only the chosen components; the result is the combination; a failed supplementary repeats the year; history kept", t_revised_repeats_only_the_chosen_components_and_the_result_is_combined),
    ("mixed P + F: component-level supplementaries clear the F courses, the P-only repeat remains, progression blocked", t_the_confirmed_mixed_case_with_component_level_supplementaries),
    ("PENDING AVFU: P (attendance 60% or below) plus absence is unresolved and blocked; ordinary P / AB work", t_the_p_and_absence_overlap_is_pending_and_blocked_while_ordinary_cases_work),
    ("PG/PhD marks untouched; a New sheet never carries marks", t_pg_phd_and_sap_gradesheet_marks_are_untouched),
]

if __name__ == "__main__":
    T.entry("UG component-level repeat", TESTS, world=False, level="UG")
