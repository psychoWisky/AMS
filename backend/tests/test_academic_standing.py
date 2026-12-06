"""AMS academic standing (AMS-SAP integration): the F-grade progression rule, published-result history and CGPA of repeated semesters.

Runs on a DISPOSABLE loopback database (tests/sap_harness.py); the development database is never touched. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_academic_standing"""
from tests.sap_harness import *  # noqa: F401,F403  (creates + verifies the disposable database and points the application at it - must come first)
from tests import sap_harness as H

import hashlib
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import select, text

from app.core.academic_standing import NOT_APPLICABLE, PROCEED, REPEAT, UNAVAILABLE, compute_standing, count_f
from app.core.grading_calc import compute_entry_outcome
from app.core.result_service import cgpa_for, cgpa_text, gpa_text, is_withheld, ordered_results
from app.core.security import create_access_token
from app.models.academic import Semester
from app.models.audit import AuditLog
from app.models.course import Course, CourseOffering
from app.models.grading import StudentSemesterResult, StudentSemesterResultCourse, StudentSemesterResultVersion
from app.models.user import RefreshToken, UserRole

OUTSTANDING = ("AB", "F", "I", "US")
_N = [0]
CTX: dict = {}


async def _sem(cal, name="Semester I", sem_type="odd", start=date(2099, 1, 1)):
    async with H.AsyncSessionLocal() as db:
        s = Semester(calendar_id=cal, name=name, sem_type=sem_type, start_date=start, end_date=date(start.year, start.month, 28))
        db.add(s)
        await db.commit()
        return s.id


async def _student(key):
    return await H.mk_user(key, UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])


async def _offerings(cal, sem, n):
    """n dummy course offerings in `sem` (result lines reference one each)."""
    out = []
    async with H.AsyncSessionLocal() as db:
        for i in range(n):
            _N[0] += 1
            c = Course(course_number=f"ZZAS{H.TAG}{_N[0]}", title=f"ZZTEST standing course {_N[0]}", credit_theory=2, credit_practical=0, course_type="theory", program_level="PG",
                       category="core", credit_type="credit")
            db.add(c)
            await db.flush()
            o = CourseOffering(calendar_id=cal, semester_id=sem, course_id=c.id, status="published")
            db.add(o)
            await db.flush()
            out.append((c.id, o.id))
        await db.commit()
    return out


async def make_result(student, sem, grades, *, cal=None, published=True, version=1, gpa="7.5", with_courses=True, status=None):
    """A compiled/published result of `student` in `sem` with one course line per grade. Published = a version snapshot is written the way `coe_publish` does."""
    offs = await _offerings(cal, sem, len(grades)) if with_courses else []
    now = datetime.now(timezone.utc)
    async with H.AsyncSessionLocal() as db:
        r = StudentSemesterResult(student_id=student, semester_id=sem, calendar_id=cal, result_status="pass", status=status or ("published" if published else "compiled"), version=version,
                                  gpa=Decimal(gpa) if gpa is not None else None, student_name="ZZTEST", compiled_at=now, published_at=now if published else None)
        db.add(r)
        await db.flush()
        lines = []
        for i, g in enumerate(grades):
            if with_courses:
                db.add(StudentSemesterResultCourse(result_id=r.id, offering_id=offs[i][1], course_id=offs[i][0], course_number=f"C{i}", course_title=f"Course {i}", credits=Decimal("2"),
                                                   grade_letter=g, grade_points=Decimal("0"), credit_points=Decimal("0"), sort_order=i))
            lines.append({"grade_letter": g, "course_number": f"C{i}", "course_title": f"Course {i}"})
        if published:
            db.add(StudentSemesterResultVersion(result_id=r.id, student_id=student, semester_id=sem, version=version, result_status="pass", gpa=Decimal(gpa) if gpa is not None else None,
                                                withheld=any(g in OUTSTANDING for g in grades), f_count=count_f(lines), lines=lines, published_at=now, source="publish"))
        await db.commit()
        return r.id


async def standing(student, sem, seq, level=None):
    async with H.AsyncSessionLocal() as db:
        return await compute_standing(db, student, sem, seq, level=level)


async def _setup():
    if CTX:
        return
    CTX["cal"] = await H.new_calendar("std")
    CTX["sem1"] = await _sem(CTX["cal"], "Semester I", "odd", date(2099, 1, 1))
    CTX["sem2"] = await _sem(CTX["cal"], "Semester II", "even", date(2099, 7, 1))


# ── thresholds ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_first_semester_allows_up_to_three_f_grades():
    await _setup()
    for n, want in ((0, PROCEED), (3, PROCEED), (4, REPEAT)):
        s = await _student(f"as_f1_{n}")
        sem = await _sem(CTX["cal"], f"S1-{n}", "odd", date(2099, 1, 1 + n))
        await make_result(s, sem, ["F"] * n + ["A", "B"], cal=CTX["cal"])
        st = await standing(s, sem, 1)
        assert st.state == want and st.f_count == n and st.limit == 3, (n, st)
        assert st.blocks_progression is (want == REPEAT)


async def t_later_semesters_allow_up_to_two_f_grades():
    await _setup()
    for seq in (2, 3, 4):
        for n, want in ((0, PROCEED), (2, PROCEED), (3, REPEAT)):
            s = await _student(f"as_f{seq}_{n}")
            sem = await _sem(CTX["cal"], f"S{seq}-{n}", "even", date(2099, 2, 1 + n))
            await make_result(s, sem, ["F"] * n + ["A"], cal=CTX["cal"], with_courses=False)
            st = await standing(s, sem, seq)
            assert st.state == want and st.f_count == n and st.limit == 2, (seq, n, st)


async def t_f_for_marks_and_f_for_unauthorised_absence_count_equally_and_other_grades_do_not():
    comps = [{"code": "end", "component_type": "theory", "max_marks": 100}]
    f_marks = compute_entry_outcome(comps, {"end": Decimal("30")}, theory_pass_marks=Decimal("40"))
    f_absent = compute_entry_outcome(comps, {}, is_absent=True, absent_type="unauthorized")
    ab = compute_entry_outcome(comps, {}, is_absent=True, absent_type="authorized")
    passed = compute_entry_outcome(comps, {"end": Decimal("85")}, theory_pass_marks=Decimal("40"))
    assert f_marks["grade_letter"] == "F" and f_absent["grade_letter"] == "F" and ab["grade_letter"] == "AB" and passed["grade_letter"] != "F"
    grades = [f_marks["grade_letter"], f_absent["grade_letter"], ab["grade_letter"], passed["grade_letter"], "I", "US", "S", "P", "A+", "C"]
    assert count_f([{"grade_letter": g} for g in grades]) == 2, "both causes of F count; AB, I, US, S and passing grades never do"
    await _setup()
    s = await _student("as_causes")
    sem = await _sem(CTX["cal"], "causes", "odd", date(2099, 3, 1))
    await make_result(s, sem, grades, cal=CTX["cal"], with_courses=False)
    st = await standing(s, sem, 1)
    assert st.f_count == 2 and st.state == PROCEED and st.withheld is True            # AB / F / I / US are outstanding: the result is withheld AND still has a standing
    s2 = await _student("as_causes2")
    sem2 = await _sem(CTX["cal"], "causes2", "odd", date(2099, 3, 2))
    await make_result(s2, sem2, [f_marks["grade_letter"], f_absent["grade_letter"], "F", "F", ab["grade_letter"]], cal=CTX["cal"], with_courses=False)
    assert (await standing(s2, sem2, 1)).state == REPEAT                              # four F grades (two causes) exceed the first-semester limit of 3


# ── published results only; history; revised results ──────────────────────────────────────────────────────────────────────────────────────────────

async def t_only_published_results_decide_and_revised_results_keep_the_history():
    await _setup()
    s = await _student("as_hist")
    sem = await _sem(CTX["cal"], "hist", "odd", date(2099, 4, 1))
    coe = await H.mk_user("as_coe", UserRole.CONTROLLER_OF_EXAMINATION)
    tok = await _token(coe)
    # nothing published: unavailable (fail closed), even though a compiled result exists
    rid = await make_result(s, sem, ["F", "F", "F", "F", "A"], cal=CTX["cal"], published=False, status="compiled")
    st = await standing(s, sem, 1)
    assert st.state == UNAVAILABLE and st.reason == "no_published_result", st
    # publish through the real endpoint: a snapshot of the version is stored, with an audit entry
    r = await H.call("POST", "/results/coe/publish", tok, json={"result_ids": [str(rid)]})
    assert r.status_code == 200 and r.json()["published"] == [str(rid)], r.text
    st = await standing(s, sem, 1)
    assert st.state == REPEAT and st.f_count == 4 and st.result_version == 1, st
    async with H.AsyncSessionLocal() as db:
        v = (await db.execute(select(StudentSemesterResultVersion).where(StudentSemesterResultVersion.result_id == rid))).scalar_one()
        assert v.source == "publish" and v.f_count == 4 and v.withheld is True and len(v.lines) == 5 and v.published_by == coe
        assert (await db.scalar(select(AuditLog.id).where(AuditLog.action == "results.publish", AuditLog.entity_id == str(rid)))) is not None
    # a REVISED gradesheet is compiled again: the live row turns `compiled` with new lines (v2) - the published v1 stays in force until v2 is published
    async with H.AsyncSessionLocal() as db:
        res = await db.get(StudentSemesterResult, rid, populate_existing=True)
        for c in list(res.courses):
            await db.delete(c)
        await db.flush()
        offs = await _offerings(CTX["cal"], sem, 5)
        for i, g in enumerate(["F", "A", "A", "A", "A"]):
            db.add(StudentSemesterResultCourse(result_id=rid, offering_id=offs[i][1], course_id=offs[i][0], course_number=f"C{i}", course_title=f"Course {i}", credits=Decimal("2"),
                                               grade_letter=g, grade_points=Decimal("0"), credit_points=Decimal("0"), sort_order=i))
        res.status, res.version, res.published_at = "compiled", 2, None
        await db.commit()
    st = await standing(s, sem, 1)
    assert st.state == REPEAT and st.result_version == 1, "an unpublished recompile must not change the standing"
    r = await H.call("POST", "/results/coe/publish", tok, json={"result_ids": [str(rid)]})
    assert r.status_code == 200 and r.json()["published"] == [str(rid)], r.text
    st = await standing(s, sem, 1)
    assert st.state == PROCEED and st.f_count == 1 and st.result_version == 2, st
    # both published versions are traceable; the first one is unchanged
    vr = await H.call("GET", f"/results/{rid}/versions", tok)
    assert vr.status_code == 200, vr.text
    vers = vr.json()["versions"]
    assert [x["version"] for x in vers] == [2, 1] and vers[1]["f_count"] == 4 and vers[0]["f_count"] == 1 and len(vers[1]["lines"]) == 5, vers
    # a revised result that INCREASES the F count (e.g. a make-up that is failed) is recalculated in the same way
    async with H.AsyncSessionLocal() as db:
        res = await db.get(StudentSemesterResult, rid, populate_existing=True)
        res.status, res.version, res.published_at = "compiled", 3, None
        for i, c in enumerate(sorted(res.courses, key=lambda c: c.sort_order)):
            c.grade_letter = "F" if i < 4 else "A"
        await db.commit()
    assert (await H.call("POST", "/results/coe/publish", tok, json={"result_ids": [str(rid)]})).status_code == 200
    st = await standing(s, sem, 1)
    assert st.state == REPEAT and st.f_count == 4 and st.result_version == 3, st
    # only the Controller of Examination / Super Admin may read the history
    stu = await H.student_token if False else None
    assert (await H.call("GET", f"/results/{rid}/versions", await _token(s))).status_code == 403


async def t_the_withheld_mechanism_is_unchanged():
    await _setup()
    s = await _student("as_wh")
    sem = await _sem(CTX["cal"], "wh", "odd", date(2099, 4, 5))
    rid = await make_result(s, sem, ["AB", "A", "A"], cal=CTX["cal"])
    async with H.AsyncSessionLocal() as db:
        r = await db.get(StudentSemesterResult, rid)
        assert is_withheld(r) and gpa_text(r) == "WH"
        ordered = await ordered_results(db, s)
        assert cgpa_text(ordered, rid) == "WH"
    st = await standing(s, sem, 2)
    assert st.state == PROCEED and st.withheld is True and st.f_count == 0, "AB is outstanding (withheld) but is not an F grade"


# ── scope and fail-closed behaviour ───────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_only_masters_and_phd_are_in_scope_and_ug_is_never_blocked():
    await _setup()
    s = await _student("as_scope")
    sem = await _sem(CTX["cal"], "scope", "odd", date(2099, 4, 9))
    await make_result(s, sem, ["F"] * 5, cal=CTX["cal"], with_courses=False)
    try:
        for level, want in (("PG", REPEAT), ("PhD", REPEAT), ("UG", NOT_APPLICABLE)):
            await H.sql("update ams_programs set level = :l where id = :p", l=level, p=H.W["prog"])
            st = await standing(s, sem, 1)
            assert st.state == want, (level, st)
            assert st.blocks_progression is (want == REPEAT), "UG (not applicable) never blocks"
    finally:
        await H.sql("update ams_programs set level = 'PG' where id = :p", p=H.W["prog"])


async def t_whatever_cannot_be_established_is_unavailable_never_proceed():
    await _setup()
    s = await _student("as_closed")
    sem = await _sem(CTX["cal"], "closed", "odd", date(2099, 4, 12))
    for args, reason in (((None, 1), "semester_not_mapped"), ((sem, None), "term_unknown"), ((sem, 0), "term_unknown"), ((sem, 1), "no_published_result")):
        st = await standing(s, *args)
        assert st.state == UNAVAILABLE and st.reason == reason and st.blocks_progression, (args, st)


# ── CGPA: the repeated semester replaces the failed attempt ───────────────────────────────────────────────────────────────────────────────────────

async def t_cgpa_uses_the_repeated_semester_and_not_the_failed_attempt():
    await _setup()
    s = await _student("as_cgpa")
    a = await _sem(CTX["cal"], "A", "odd", date(2099, 5, 1))
    b = await _sem(CTX["cal"], "B failed", "even", date(2099, 5, 10))
    c = await _sem(CTX["cal"], "C repeat of B", "even", date(2099, 5, 20))
    ra = await make_result(s, a, ["A"], cal=CTX["cal"], gpa="8.0")
    rb = await make_result(s, b, ["F", "F", "F"], cal=CTX["cal"], gpa="2.0")
    rc = await make_result(s, c, ["B"], cal=CTX["cal"], gpa="7.0")
    sc = await H.scenario("as_cgpa_sc", open_window=False, eligible=False, with_fee=False)       # a batch / terms to hang a placement on
    async with H.AsyncSessionLocal() as db:
        b2 = await db.scalar(text("select id from ams_sap_batches where id = :b"), {"b": sc["batch"]})
    batch2 = (await H.call("POST", "/sap/admin/batches", sc["admin"], json={"programme_id": str(H.W["prog"]), "admission_calendar_id": str(await H.new_calendar("as_cgpa_b2", 2100)), "name": f"ZZT-{H.TAG}-cgpa2"})).json()["id"]

    async def view(include):
        async with H.AsyncSessionLocal() as db:
            ordered = await ordered_results(db, s, include_result_id=include)
            return {str(r.id): (cgpa_text(ordered, r.id), getattr(r, "superseded_by_repeat", False)) for r in ordered}

    before = await view(rc)
    assert before[str(rc)][0] == "WH", "while the failed attempt still counts, its outstanding F grades keep the CGPA withheld (the existing mechanism)"
    await H.sql("insert into ams_sap_repeat_placements (id, student_id, original_batch_id, repeat_term_id, failed_ams_semester_id, target_batch_id, status, remark, placed_by, readmission_ams_semester_id) "
                "values (gen_random_uuid(), :s, :b1, :t, :f, :b2, 'readmitted', 'ZZTEST', :by, :r)", s=s, b1=sc["batch"], t=H.W["terms"][0], f=b, b2=batch2,
                by=await H.scalar("select id from ams_users where email = :e", e=H.email("adm1")), r=c)
    after = await view(rc)
    assert after[str(rb)] == (None, True), "the failed attempt stays in the history list but has no CGPA of its own"
    assert after[str(rc)] == ("7.500", False), after[str(rc)]                 # mean of the semester GPAs 8.0 (A) and 7.0 (the repeated semester): 7.5
    assert after[str(ra)][1] is False
    # the failed attempt is replaced only once the repeated attempt is PUBLISHED
    await H.sql("update ams_student_semester_results set status = 'compiled' where id = :r", r=rc)
    mid = await view(rb)
    assert mid[str(rb)][1] is False, "an unpublished repeat result supersedes nothing"
    # the original failed result and its published version are untouched
    async with H.AsyncSessionLocal() as db:
        assert (await db.scalar(select(StudentSemesterResultVersion.f_count).where(StudentSemesterResultVersion.result_id == rb))) == 3


async def _placement(student, failed_sem, repeat_sem, status="readmitted"):
    """A repeat placement row written directly (the placement workflow itself is covered in test_sap_academic_integration)."""
    sc = await H.scenario(f"as_pl{_N[0]}", open_window=False, eligible=False, with_fee=False)
    _N[0] += 1
    b2 = (await H.call("POST", "/sap/admin/batches", sc["admin"], json={"programme_id": str(H.W["prog"]), "admission_calendar_id": str(await H.new_calendar(f"as_plb{_N[0]}", 2100 + _N[0])),
                                                                        "name": f"ZZT-{H.TAG}-plb{_N[0]}"})).json()["id"]
    await H.sql("insert into ams_sap_repeat_placements (id, student_id, original_batch_id, repeat_term_id, failed_ams_semester_id, target_batch_id, status, remark, placed_by, readmission_ams_semester_id) "
                "values (gen_random_uuid(), :s, :b1, :t, :f, :b2, :st, 'ZZTEST', :by, :r)", s=student, b1=sc["batch"], t=H.W["terms"][0], f=failed_sem, b2=b2, st=status,
                by=await H.scalar("select id from ams_users where email = :e", e=H.email("adm1")), r=repeat_sem if status == "readmitted" else None)


async def _cgpas(student, include=None):
    async with H.AsyncSessionLocal() as db:
        ordered = await ordered_results(db, student, include_result_id=include)
        return {str(r.id): (cgpa_text(ordered, r.id), bool(getattr(r, "superseded_by_repeat", False))) for r in ordered}


async def t_cgpa_audit_repeat_semester_regressions():
    await _setup()
    # 1. FIRST-semester repeat: the failed first semester is superseded, the repeat is the operative first semester (GPA only, no CGPA) and a later semester's CGPA excludes the failed attempt
    s = await _student("as_cg2")
    f1 = await _sem(CTX["cal"], "FS failed", "odd", date(2098, 1, 10))
    r1 = await _sem(CTX["cal"], "FS repeat", "odd", date(2098, 6, 10))
    n2 = await _sem(CTX["cal"], "Second", "even", date(2098, 9, 10))
    rf = await make_result(s, f1, ["F", "F", "F", "F"], cal=CTX["cal"], gpa="1.0")
    rr = await make_result(s, r1, ["A", "B"], cal=CTX["cal"], gpa="8.0")
    rn = await make_result(s, n2, ["B"], cal=CTX["cal"], gpa="6.0")
    snap = await H.scalar("select count(*) from ams_student_semester_result_courses where result_id = :r", r=rf)
    await _placement(s, f1, r1, "placed")
    v = await _cgpas(s)
    assert v[str(rf)][1] is False and v[str(rn)][0] == "WH", "a placement that is only 'placed' supersedes nothing (the failed attempt still counts and withholds)"
    await H.sql("update ams_sap_repeat_placements set status = 'cancelled', readmission_ams_semester_id = null where student_id = :s", s=s)
    assert (await _cgpas(s))[str(rf)][1] is False, "a cancelled placement supersedes nothing"
    await H.sql("update ams_sap_repeat_placements set status = 'readmitted', readmission_ams_semester_id = :r where student_id = :s", s=s, r=r1)
    v = await _cgpas(s)
    assert v[str(rf)] == (None, True) and v[str(rr)] == (None, False), "the repeat is the operative FIRST semester: GPA only, no CGPA"
    assert v[str(rn)] == ("7.000", False), v[str(rn)]                        # (8.0 + 6.0) / 2: the failed 1.0 is excluded
    # 2. nothing is deleted or rewritten: result, lines, published versions of the failed attempt are intact and visible through the GPA endpoint
    assert await H.scalar("select status from ams_student_semester_results where id = :r", r=rf) == "published"
    assert await H.scalar("select gpa::text from ams_student_semester_results where id = :r", r=rf) == "1.0000" or await H.scalar("select gpa from ams_student_semester_results where id = :r", r=rf) == Decimal("1.0")
    assert await H.scalar("select count(*) from ams_student_semester_result_courses where result_id = :r", r=rf) == snap == 4
    assert await H.scalar("select count(*) from ams_student_semester_result_versions where result_id = :r", r=rf) >= 1
    g = (await H.call("GET", f"/grading/student/{s}/gpa", await _token(s))).json()
    rows = {x["result_id"]: x for x in g["semesters"]}
    assert set(rows) == {str(rf), str(rr), str(rn)}, "every published result stays in the history list"
    assert rows[str(rf)]["cgpa"] is None and rows[str(rn)]["cgpa"] == "7.000" and g["cgpa"] == "7.000", g
    # 3. a SECOND repeat of the same semester: both earlier attempts are superseded once the last one is published
    s2 = await _student("as_cg3")
    a = await _sem(CTX["cal"], "S2 base", "odd", date(2097, 1, 10))
    b = await _sem(CTX["cal"], "S2 failed 1", "even", date(2097, 6, 10))
    c = await _sem(CTX["cal"], "S2 failed 2", "even", date(2098, 6, 11))
    d = await _sem(CTX["cal"], "S2 passed", "even", date(2099, 6, 12))
    ra, rb, rc, rd = (await make_result(s2, a, ["A"], cal=CTX["cal"], gpa="8.0"), await make_result(s2, b, ["F", "F", "F"], cal=CTX["cal"], gpa="2.0"),
                      await make_result(s2, c, ["F", "F", "F"], cal=CTX["cal"], gpa="3.0"), await make_result(s2, d, ["A"], cal=CTX["cal"], gpa="9.0"))
    await _placement(s2, b, c)
    await _placement(s2, c, d)
    v = await _cgpas(s2)
    assert v[str(rb)][1] and v[str(rc)][1] and not v[str(ra)][1] and not v[str(rd)][1] and v[str(rd)][0] == "8.500", v
    # 4. other students and an unrelated semester are untouched by someone else's repeat
    other = await _student("as_cg4")
    x1, x2 = await _sem(CTX["cal"], "O1", "odd", date(2096, 1, 10)), await _sem(CTX["cal"], "O2", "even", date(2096, 6, 10))
    o1, o2 = await make_result(other, x1, ["A"], cal=CTX["cal"], gpa="7.0"), await make_result(other, x2, ["B"], cal=CTX["cal"], gpa="5.0")
    assert (await _cgpas(other))[str(o2)] == ("6.000", False)
    # 5. revising the repeated semester (recompile -> not published) never changes the failed attempt's own record, and republishing restores the CGPA
    await H.sql("update ams_student_semester_results set status = 'compiled' where id = :r", r=rd)
    assert (await _cgpas(s2))[str(rc)][1] is False, "published-only: the failed attempt counts again until the repeat is re-published"
    await H.sql("update ams_student_semester_results set status = 'published' where id = :r", r=rd)
    assert (await _cgpas(s2))[str(rd)][0] == "8.500"
    assert await H.scalar("select count(*) from ams_student_semester_results where student_id = :s", s=s2) == 4, "no result was deleted"


async def _token(user_id):
    async with H.AsyncSessionLocal() as db:
        rt = uuid.uuid4()
        db.add(RefreshToken(id=rt, user_id=user_id, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(), device_info="ZZTEST-standing"))
        await db.commit()
    return create_access_token(str(user_id), {"sid": str(rt)})


TESTS = [
    ("first semester: 0 and 3 F grades may proceed, 4 repeat", t_first_semester_allows_up_to_three_f_grades),
    ("second semester onwards: 0 and 2 F grades may proceed, 3 repeat", t_later_semesters_allow_up_to_two_f_grades),
    ("F for marks and F for unauthorised absence count equally; AB, I, US, S and passing grades never do", t_f_for_marks_and_f_for_unauthorised_absence_count_equally_and_other_grades_do_not),
    ("only PUBLISHED results decide; a revised result recalculates the standing; every published version stays traceable", t_only_published_results_decide_and_revised_results_keep_the_history),
    ("the withheld (WH) mechanism is unchanged and a withheld result still has a standing", t_the_withheld_mechanism_is_unchanged),
    ("Master's and PhD are in scope; UG is never blocked", t_only_masters_and_phd_are_in_scope_and_ug_is_never_blocked),
    ("whatever cannot be established is unavailable (fail closed), never proceed", t_whatever_cannot_be_established_is_unavailable_never_proceed),
    ("CGPA uses the repeated semester, not the failed attempt (and only once the repeat is published)", t_cgpa_uses_the_repeated_semester_and_not_the_failed_attempt),
    ("CGPA audit: first-semester repeat, placed/cancelled placements, second repeat, history and gradesheets preserved, other students unaffected", t_cgpa_audit_repeat_semester_regressions),
]

if __name__ == "__main__":
    entry("AMS academic standing", TESTS, level="PG")
