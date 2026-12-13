"""UG (undergraduate) professional-year workflow, end to end over HTTP on a DISPOSABLE loopback database (tests/sap_harness.py): explicit professional-year assignment,
UG offerings and automatic enrolment, the UG gradesheet (fixed components, best-two internal), the peer / HOD / Incharge / CoE approval chain with the 24-hour rule,
CoE theory marks, course outcomes with the INDEPENDENT thresholds (theory 30/60, practical 20/40), professional-year result compilation / publication (withheld when any
course fails), the isolated student-visibility policy, audit records, and the protection of PG/PhD semesters, results, registration and SAP. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_ug_workflow"""
from tests.sap_harness import *  # noqa: F401,F403  (creates + verifies the disposable database and points the application at it - must come first)
from tests import sap_harness as H

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.core import gradesheet_flow as flow
from app.core.config import settings
from app.core.sap import ams_gate
from app.models.academic import Semester
from app.models.course import Course, CourseOffering, OfferingFaculty
from app.models.enrollment import StudentEnrollment
from app.models.research import AdvisoryCommittee
from app.models.user import Department, Program, User, UserRole, UserRoleAssignment
from tests.test_academic_standing import _token
from tests.test_sap_academic_integration import Enforced

W: dict = {"u": {}, "tok": {}, "off": {}, "course": {}, "sheet": {}}
REAL_NOW = flow.now


# ── world ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def mk(key, role, dept=None, program=None, college=None):
    async with H.AsyncSessionLocal() as db:
        u = User(email=H.email(key), first_name="ZZTEST", last_name=f"UG{key}", role=role, is_active=True, is_verified=True, hashed_password=H._PWH, mobile="9876543210",
                 department_id=dept, program_id=program, student_roll=f"ZZ{H.TAG}{key}"[:30] if role == UserRole.STUDENT else None,
                 date_of_birth=None if role != UserRole.STUDENT else datetime(2003, 1, 1).date(), gender="Male" if role == UserRole.STUDENT else None,
                 father_name="ZZTEST Father" if role == UserRole.STUDENT else None, address="ZZTEST Address" if role == UserRole.STUDENT else None)
        db.add(u)
        await db.flush()
        db.add(UserRoleAssignment(user_id=u.id, role=role, department_id=dept if role in (UserRole.HOD, UserRole.FACULTY) else None, college_id=college))
        await db.commit()
    W["u"][key] = u.id
    W["tok"][key] = await _token(u.id)


async def api(method, path, who, **kw):
    return await H.call(method, path, W["tok"][who], **kw)


def uid(key):
    return str(W["u"][key])


async def waiting(who, stage) -> int:
    """Dashboard 'Needs your action' items of the UG batch review at the given stage (Request Tracker)."""
    return sum(1 for i in (await api("GET", "/requests/summary", who)).json()["action"] if i["module"] == "ug_batch_review" and stage in (i["current_stage"] or ""))


async def dean_of(program):
    """The Dean (Dean Veterinary) of a college that offers `program`: created once, linked to every programme asked for."""
    from app.models.user import College, CollegeProgram
    async with H.AsyncSessionLocal() as db:
        if "dean" not in W["u"]:
            col = College(name=f"ZZTEST Dean College {H.TAG}", code=f"ZZTCD{H.TAG}"[:20])
            db.add(col)
            await db.commit()
            W["dean_college"] = col.id
            await mk("dean", UserRole.DEAN_VETERINARY, college=col.id)
        if not (await db.execute(select(CollegeProgram.id).where(CollegeProgram.college_id == W["dean_college"], CollegeProgram.program_id == program))).first():
            db.add(CollegeProgram(college_id=W["dean_college"], program_id=program))
            await db.commit()


async def moderate(cal, program, year, *, grace=None, p1="fac2", p2="fac3"):
    """MANDATORY moderation of a batch before publication: committee (UG Dean + two faculty chosen by the UG Incharge), Professor 1 proposes (zero grace with a remark
    by default, or `grace` = (offering_id, component, marks)), Professor 2 approves, the Dean approves. Returns the committee id."""
    await dean_of(program)
    batch = {"calendar_id": str(cal), "program_id": str(program), "professional_year": year}
    for step, who, extra in (("forward", "coe", {}), ("decide", "incv", {"decision": "moderation"})):      # the Incharge Academic Cell (UG) sends the compiled batch to moderation
        r = await api("POST", f"/ug/batch-review/{step}", who, json={**batch, **extra})
        assert r.status_code in (200, 409), r.text
    r = await api("POST", "/ug/moderation/committees", "incv", json={"calendar_id": str(cal), "program_id": str(program), "professional_year": year})
    if r.status_code == 201:
        cid = r.json()["id"]
    else:
        assert r.status_code == 409, r.text
        cid = next(c["id"] for c in (await api("GET", f"/ug/moderation/committees?calendar_id={cal}&program_id={program}&professional_year={year}", "adm")).json())
    for seat, who in ((1, p1), (2, p2)):
        r = await api("PUT", f"/ug/moderation/committees/{cid}/members", "incv", json={"seat": seat, "faculty_id": uid(who), "reason": "ZZTEST change of member"})
        assert r.status_code == 200, r.text
    assert await waiting(p1, "Professor 1") >= 1, "Professor 1 has the batch waiting on the dashboard"
    body = {"no_grace": True, "remark": "ZZTEST moderated: no grace needed"} if grace is None else {"offering_id": str(grace[0]), "component": grace[1], "marks": str(grace[2])}
    r = await api("POST", f"/ug/moderation/committees/{cid}/proposals", p1, json=body)
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    assert await waiting(p2, "Professor 2") >= 1
    assert (await api("POST", f"/ug/moderation/proposals/{pid}/review", p2, json={"approve": True})).json()["status"] == "pending_dean"
    assert await waiting("dean", "Dean") >= 1
    r = await api("POST", f"/ug/moderation/proposals/{pid}/dean", "dean", json={"approve": True, "remark": "ZZTEST approved"})
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text
    assert await waiting("coe", "CoE to publish") >= 1
    return cid


async def audit_count(action, entity_id=None) -> int:
    q, p = "select count(*) from ams_audit_logs where action = :a", {"a": action}
    if entity_id:
        q, p = q + " and entity_id = :e", {**p, "e": str(entity_id)}
    return await H.scalar(q, **p)


async def t_a_world():
    W["cal"] = await H.new_calendar("ug", 2099)
    async with H.AsyncSessionLocal() as db:
        d1 = Department(name=f"ZZTEST UG D1 {H.TAG}", code=f"ZU1{H.TAG}", stream="veterinary")
        d2 = Department(name=f"ZZTEST UG D2 {H.TAG}", code=f"ZU2{H.TAG}", stream="veterinary")
        pa = Program(name=f"ZZTEST UG Vet {H.TAG}", code=f"ZZTUA{H.TAG}"[:20], level="UG", faculty="Veterinary", duration_years=5, is_active=True)
        pb = Program(name=f"ZZTEST UG Fish {H.TAG}", code=f"ZZTUB{H.TAG}"[:20], level="UG", faculty="Fishery", duration_years=4, is_active=True)
        pg = Program(name=f"ZZTEST PG {H.TAG}", code=f"ZZTUP{H.TAG}"[:20], level="PG", faculty="Veterinary", duration_years=2, is_active=True)
        db.add_all([d1, d2, pa, pb, pg])
        await db.flush()
        W.update(d1=d1.id, d2=d2.id, pa=pa.id, pb=pb.id, pg=pg.id)
        for n, lvl in (("c1", "UG"), ("c2", "UG"), ("c3", "UG"), ("c4", "UG"), ("c5", "UG"), ("cpg", "PG")):
            c = Course(course_number=f"ZZU{H.TAG}{n}", title=f"ZZTEST UG course {n}", department_id=d1.id, credit_theory=2, credit_practical=1, course_type="both", program_level=lvl,
                       category="core", credit_type="credit")
            db.add(c)
            await db.flush()
            W["course"][n] = c.id
        await db.commit()
    for k, role, dept in (("fac1", UserRole.FACULTY, W["d1"]), ("fac2", UserRole.FACULTY, W["d1"]), ("fac3", UserRole.FACULTY, W["d1"]), ("hod1", UserRole.HOD, W["d1"]),
                          ("hod2", UserRole.HOD, W["d2"]), ("incv", UserRole.INCHARGE_ACADEMIC_CELL_UG_VETERINARY, None), ("incf", UserRole.INCHARGE_ACADEMIC_CELL_UG_FISHERY, None),
                          ("coe", UserRole.CONTROLLER_OF_EXAMINATION, None), ("adm", UserRole.SUPER_ADMIN, None), ("dpgs", UserRole.DPGS, None)):
        await mk(k, role, dept)
    for k, prog in (("s1", W["pa"]), ("s2", W["pa"]), ("s3", W["pa"]), ("s4", W["pa"]), ("s5", W["pb"]), ("spg", W["pg"])):
        await mk(k, UserRole.STUDENT, W["d1"], prog)


# ── schema ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_schema_is_at_head_and_existing_gradesheets_stay_standard():
    assert await H.scalar("select version_num from alembic_version") == H.alembic_head() == "0088_dean_roles"
    for t in ("ams_ug_year_assignments", "ams_ug_entry_outcomes", "ams_ug_year_results", "ams_ug_year_result_courses"):
        assert await H.scalar("select to_regclass(:n) is not null", n=t), t
    assert (await H.scalar("select column_default from information_schema.columns where table_name='ams_grade_sheets' and column_name='scheme'")).startswith("'standard'")
    assert await H.scalar("select count(*) from ams_grade_sheets where scheme <> 'standard'") == 0
    assert await H.scalar("select count(*) from ams_course_offerings where professional_year is not null") == 0


# ── professional-year assignment ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_professional_year_assignment_is_explicit_scoped_and_audited():
    for who in ("hod1", "fac1", "s1", "coe", "dpgs"):
        assert (await api("PUT", f"/ug/students/{uid('s1')}/professional-year", who, json={"professional_year": 1})).status_code == 403, who
    assert (await api("PUT", f"/ug/students/{uid('s1')}/professional-year", "adm", json={"professional_year": 5})).status_code == 422       # no 5th professional year
    assert (await api("PUT", f"/ug/students/{uid('s1')}/professional-year", "adm", json={"professional_year": 0})).status_code == 422
    assert (await api("PUT", f"/ug/students/{uid('spg')}/professional-year", "adm", json={"professional_year": 1})).status_code == 404        # a PG student has no professional year
    r = await api("PUT", f"/ug/students/{uid('s1')}/professional-year", "incv", json={"professional_year": 1, "remark": "ZZTEST admitted"})   # the Veterinary UG Incharge, own scope
    assert r.status_code == 200 and r.json()["previous"] is None, r.text
    assert (await api("PUT", f"/ug/students/{uid('s5')}/professional-year", "incv", json={"professional_year": 1})).status_code == 404         # Fishery programme: out of scope
    assert (await api("PUT", f"/ug/students/{uid('s5')}/professional-year", "incf", json={"professional_year": 4})).status_code == 200           # 4th Professional (the extra six months are not a 5th year)
    r = await api("POST", "/ug/students/professional-year", "adm", json={"student_ids": [uid("s2"), uid("s3"), uid("spg")], "professional_year": 1})
    assert [x["student_id"] for x in r.json()["assigned"]] == [uid("s2"), uid("s3")] and len(r.json()["errors"]) == 1, r.text
    assert (await api("PUT", f"/ug/students/{uid('s4')}/professional-year", "adm", json={"professional_year": 3})).status_code == 200
    r = await api("GET", "/ug/students", "incv")
    ids = {x["id"]: x for x in r.json()}
    assert uid("s1") in ids and uid("s5") not in ids and ids[uid("s4")]["professional_year_label"] == "3rd Professional"
    assert (await api("PUT", f"/ug/students/{uid('s5')}/professional-year", "adm", json={"professional_year": 1, "remark": "ZZTEST corrected"})).json()["previous"] == 4      # an administrator can change it
    assert await audit_count("ug.year.assign") >= 6
    assert await H.scalar("select count(*) from ams_ug_year_assignments where student_id = :s", s=W["u"]["s5"]) == 1               # one row per student


# ── offerings and automatic enrolment ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def offer(key, course, who="hod1", dept="d1", prog="pa", year=1, faculty=("fac1", "fac2"), leader="fac1", **extra):
    body = {"calendar_id": str(W["cal"]), "course_id": str(W["course"][course]), "department_id": str(W[dept]), "professional_year": year, "ug_program_id": str(W[prog]),
            "faculty_ids": [uid(f) for f in faculty], "leader_id": uid(leader), **extra}
    r = await api("POST", "/courses/offerings", who, json=body)
    if r.status_code == 201:
        W["off"][key] = r.json()["id"]
    return r


async def t_ug_offering_rules():
    base = {"calendar_id": str(W["cal"]), "course_id": str(W["course"]["c1"]), "department_id": str(W["d1"]), "faculty_ids": [uid("fac1"), uid("fac2")], "leader_id": uid("fac1")}
    assert (await api("POST", "/courses/offerings", "hod1", json=base)).status_code == 400                                         # a UG course needs a programme + year
    assert (await api("POST", "/courses/offerings", "hod1", json={**base, "professional_year": 5, "ug_program_id": str(W["pa"])})).status_code == 400
    assert (await api("POST", "/courses/offerings", "hod1", json={**base, "professional_year": 1, "ug_program_id": str(W["pg"])})).status_code == 400   # not a UG programme
    assert (await api("POST", "/courses/offerings", "hod1", json={**base, "course_id": str(W["course"]["cpg"]), "professional_year": 1, "ug_program_id": str(W["pa"])})).status_code == 400  # PG course
    assert (await offer("x", "c1", who="hod2", dept="d2")).status_code == 403                                                    # another department's HOD
    r = await offer("c1", "c1")
    assert r.status_code == 201, r.text
    assert (await offer("dup", "c1")).status_code == 409                                                                         # the same UG offering twice
    assert await audit_count("ug.offering.create", W["off"]["c1"]) == 1
    sem = (await H.sql("select s.sem_type, s.calendar_id, o.professional_year from ams_course_offerings o join ams_semesters s on s.id = o.semester_id where o.id = :o", o=W["off"]["c1"])).one()
    assert tuple(sem) == ("ug", W["cal"], 1), sem
    assert await H.scalar("select count(*) from ams_semesters where calendar_id = :c and sem_type = 'ug'", c=W["cal"]) == 1
    # the other offerings of the world: c2 (single teacher), c3 / c4 (3rd Professional: timeout tests), c5 (Fishery, late joiner)
    assert (await offer("c2", "c2", faculty=("fac1",))).status_code == 201
    assert (await offer("c3", "c3", year=3, faculty=("fac1", "fac2", "fac3"), leader="fac1")).status_code == 201
    assert (await offer("c4", "c4", year=3, faculty=("fac1", "fac2"), leader="fac1")).status_code == 201
    assert (await offer("c5", "c5", prog="pb", year=1)).status_code == 201
    assert await H.scalar("select count(*) from ams_semesters where calendar_id = :c and sem_type = 'ug'", c=W["cal"]) == 1              # one UG session per academic year
    # the offering carries no semester for the UI
    r = await api("GET", "/courses/offerings/all?mine=true", "hod1")
    mine = {o["id"]: o for o in r.json()}
    assert mine[W["off"]["c1"]]["professional_year"] == 1 and mine[W["off"]["c1"]]["semester_name"] is None


async def t_publishing_enrols_eligible_students_automatically_and_idempotently():
    async def enrolled(off):
        return {r[0] for r in (await H.sql("select student_id from ams_student_enrollments where offering_id = :o and status = 'approved'", o=off)).all()}
    assert await enrolled(W["off"]["c1"]) == set()
    r = await api("PATCH", f"/courses/offerings/{W['off']['c1']}/status?status=published", "hod1")
    assert r.status_code == 200 and r.json()["enrolment"] == {"eligible": 3, "enrolled_now": 3, "already_enrolled": 0}, r.text
    assert await enrolled(W["off"]["c1"]) == {W["u"]["s1"], W["u"]["s2"], W["u"]["s3"]}           # not s4 (3rd), s5 (other programme), the PG student
    for k in ("c2", "c3", "c4", "c5"):
        assert (await api("PATCH", f"/courses/offerings/{W['off'][k]}/status?status=published", "hod1")).status_code == 200
    assert await enrolled(W["off"]["c3"]) == {W["u"]["s4"]} == await enrolled(W["off"]["c4"])
    assert await enrolled(W["off"]["c5"]) == {W["u"]["s5"]}
    await H.sql("update ams_student_enrollments set remarks = 'ZZTEST kept' where offering_id = :o and student_id = :s", o=W["off"]["c1"], s=W["u"]["s3"])
    r = await api("POST", f"/ug/offerings/{W['off']['c1']}/sync-enrollments", "hod1")                # idempotent re-sync
    assert r.json() == {"eligible": 3, "enrolled_now": 0, "already_enrolled": 3}, r.text
    assert await H.scalar("select remarks from ams_student_enrollments where offering_id = :o and student_id = :s", o=W["off"]["c1"], s=W["u"]["s3"]) == "ZZTEST kept"
    assert (await api("POST", f"/ug/offerings/{W['off']['c1']}/sync-enrollments", "hod2")).status_code == 403
    assert (await api("POST", f"/ug/offerings/{W['off']['c1']}/sync-enrollments", "fac1")).status_code == 403
    # never deletes: a student moved to another year keeps the enrolment already made
    assert (await api("PUT", f"/ug/students/{uid('s2')}/professional-year", "adm", json={"professional_year": 2})).status_code == 200
    assert (await api("POST", f"/ug/offerings/{W['off']['c1']}/sync-enrollments", "hod1")).json()["eligible"] == 2
    assert W["u"]["s2"] in await enrolled(W["off"]["c1"])
    assert (await api("PUT", f"/ug/students/{uid('s2')}/professional-year", "adm", json={"professional_year": 1})).status_code == 200
    # capacity is not a UG rule
    await H.sql("update ams_course_offerings set max_enrollment = 1 where id = :o", o=W["off"]["c1"])
    assert (await api("POST", f"/ug/offerings/{W['off']['c1']}/sync-enrollments", "adm")).status_code == 200 and len(await enrolled(W["off"]["c1"])) == 3
    assert await audit_count("ug.offering.publish_enrol", W["off"]["c1"]) == 1


async def t_a_student_assigned_after_publication_is_enrolled_into_the_published_offerings_of_the_year():
    await mk("s6", UserRole.STUDENT, W["d1"], W["pb"])
    assert (await api("PUT", f"/ug/students/{uid('s6')}/professional-year", "adm", json={"professional_year": 1})).json()["enrolled_now"] == 1
    assert await H.scalar("select count(*) from ams_student_enrollments where offering_id = :o and student_id = :s and status = 'approved'", o=W["off"]["c5"], s=W["u"]["s6"]) == 1


async def t_ug_students_have_no_course_selection_or_registration():
    for k in ("s1",):
        await H.sql("update ams_users set department_id = :d where id = :u", d=W["d1"], u=W["u"][k])
        async with H.AsyncSessionLocal() as db:
            db.add(AdvisoryCommittee(student_id=W["u"][k], research_title="ZZTEST ug committee", status="members_pending"))
            await db.commit()
    r = await api("POST", "/enrollment", "s1", json={"offering_id": W["off"]["c1"]})
    assert r.status_code == 403 and "allocated" in r.json()["detail"], r.text
    sem = await H.scalar("select semester_id from ams_course_offerings where id = :o", o=W["off"]["c1"])
    r = await api("POST", "/enrollment/register", "s1", json={"calendar_id": str(W["cal"]), "semester_id": str(sem), "offering_ids": [W["off"]["c1"]]})
    assert r.status_code == 403 and "allocated" in r.json()["detail"], r.text
    me = (await api("GET", "/ug/me", "s1")).json()
    assert me["is_ug"] and me["professional_year"] == 1 and sorted(c["course_number"] for c in me["courses"]) == sorted([f"ZZU{H.TAG}c1", f"ZZU{H.TAG}c2"]), me
    assert (await api("GET", "/ug/me", "spg")).json() == {"is_ug": False}


# ── gradesheet ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def teacher_marks(it, pr):
    return {"it1": it[0], "it2": it[1], "it3": it[2], "pr1": pr[0], "pr2": pr[1]}


async def fill(sheet, per_student: dict, who="fac1"):
    body = {"entries": [{"student_id": uid(k), "component_marks": teacher_marks(*v), "attendance_percent": 85} for k, v in per_student.items()]}     # the teacher enters the attendance too
    return await api("PUT", f"/grading/sheets/{sheet}/entries", who, json=body)


async def sheet_detail(sheet, who):
    r = await api("GET", f"/grading/sheets/{sheet}", who)
    assert r.status_code == 200, (who, r.status_code, r.text)
    return r.json()


async def t_ug_gradesheet_has_fixed_components_and_never_a_pg_grade():
    r = await api("POST", "/grading/sheets", "fac3", json={"offering_id": W["off"]["c1"]})
    assert r.status_code == 404                                                                                      # not an assigned teacher
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["c1"], "gradesheet_type": "repeat"})
    assert r.status_code == 400
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["c1"], "ug_practical_max": 0})
    assert r.status_code == 400
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["c1"]})
    assert r.status_code == 201, r.text
    W["sheet"]["c1"] = r.json()["id"]
    d = await sheet_detail(W["sheet"]["c1"], "fac1")
    assert d["scheme"] == "ug" and [c["code"] for c in d["structure"]["components"]] == ["it1", "it2", "it3", "pr1", "pr2", "th1", "th2"]
    assert [c["max_marks"] for c in d["structure"]["components"]] == [30, 30, 30, 20, 20, 100, 100]
    assert (d["structure"]["total_theory_marks"], d["structure"]["theory_pass_marks"], d["structure"]["total_practical_marks"], d["structure"]["practical_pass_marks"]) == (60, 30, 40, 10)     # practical pass = half of the raw maximum
    assert len(d["entries"]) == 3 and d["ug"]["practical_max"] == {"pr1": 20, "pr2": 20} and d["permissions"]["can_edit_structure"] is False
    assert (await api("PUT", f"/grading/sheets/{W['sheet']['c1']}/structure", "fac1", json={"total_theory_marks": 100, "theory_pass_marks": 40, "theory_components": [{"code": "first_test", "max_marks": 100}]})).status_code == 400
    assert await audit_count("ug.gradesheet.create", W["sheet"]["c1"]) == 1
    # the offering with a different practical raw maximum is configurable (a second sheet is refused: every student is already covered)
    assert (await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["c1"]})).status_code == 409


async def t_mark_entry_rules_and_no_pg_grade_on_ug_entries():
    sid = W["sheet"]["c1"]
    s = {"s1": ((30, 30, 0), (20, 20)), "s2": ((30, 30, 30), (9, 9)), "s3": ((30, 30, 0), (20, 20))}
    r = await api("PUT", f"/grading/sheets/{sid}/entries", "fac1", json={"entries": [{"student_id": uid("s1"), "component_marks": {"th1": 50}}]})
    assert r.status_code == 403                                                                                      # a teacher can not enter the external theory papers
    r = await api("PUT", f"/grading/sheets/{sid}/entries", "fac1", json={"entries": [{"student_id": uid("s1"), "component_marks": {"it1": 31}}]})
    assert r.status_code == 400
    r = await api("PUT", f"/grading/sheets/{sid}/entries", "fac1", json={"entries": [{"student_id": uid("s1"), "component_marks": {"pr1": 21}}]})
    assert r.status_code == 400                                                                                      # above the practical raw maximum
    r = await api("PUT", f"/grading/sheets/{sid}/entries", "fac1", json={"entries": [{"student_id": uid("s1"), "su_grade": "S"}]})
    assert r.status_code == 400                                                                                      # S / US / I do not exist on a UG gradesheet
    assert (await api("PUT", f"/grading/sheets/{sid}/entries", "fac2", json={"entries": []})).status_code == 403    # only the creating teacher enters data
    assert (await fill(sid, {"s1": s["s1"]})).status_code == 200
    assert (await api("POST", f"/grading/sheets/{sid}/submit", "fac1")).status_code == 400                           # marks missing for s2, s3
    assert (await fill(sid, {"s2": s["s2"], "s3": s["s3"]})).status_code == 200
    d = await sheet_detail(sid, "fac1")
    e = {x["student_id"]: x for x in d["entries"]}
    assert e[uid("s1")]["ug"]["internal_20"] == "20.000" and e[uid("s1")]["ug"]["practical_40"] == "40.000" and e[uid("s1")]["ug"]["course_pass"] is None      # theory not entered yet
    assert e[uid("s1")]["grade_letter"] is None and e[uid("s1")]["grade_points"] is None and e[uid("s1")]["marks_percent"] is None
    assert await H.scalar("select count(*) from ams_grade_entries where sheet_id = :s and (grade_letter is not null or grade_points is not null or marks_percent is not null or total_marks is not null)", s=sid) == 0
    assert await audit_count("ug.gradesheet.marks_saved") >= 2


async def finish_chain(sheet, th, *, peer=None, off="c1", incharge="incv"):
    """peer (optional) -> HOD -> Incharge -> CoE theory marks -> CoE finalise."""
    if peer:
        assert (await api("POST", f"/grading/sheets/{sheet}/approve", peer)).status_code == 200
    assert (await api("POST", f"/grading/sheets/{sheet}/approve", "hod1")).status_code == 200
    assert (await api("POST", f"/grading/sheets/{sheet}/approve", incharge)).status_code == 200
    r = await api("PUT", f"/ug/gradesheets/{sheet}/theory-marks", "coe", json={"entries": [{"student_id": uid(k), "th1": v[0], "th2": v[1]} for k, v in th.items()]})
    assert r.status_code == 200, r.text
    r = await api("POST", f"/grading/sheets/{sheet}/approve", "coe")
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text


async def t_approval_sequence_peer_hod_incharge_coe_with_no_dpgs():
    sid = W["sheet"]["c1"]
    r = await api("POST", f"/grading/sheets/{sid}/submit", "fac1")
    assert r.status_code == 200 and r.json()["status"] == "instructor_pending" and r.json()["instructor_deadline_at"], r.text
    d = await sheet_detail(sid, "fac1")
    st = d["signatories"]
    assert [s["stage_type"] for s in (await api("GET", f"/grading/sheets/{sid}/approvals", "fac1")).json()["cycles"][-1]["stages"]] == ["creator", "instructor", "hod", "incharge", "coe"]   # no DPGS stage
    assert st["dpgs"] is None and st["instructors"][1]["name"] and "fac2" in W["u"]
    peer_stage = next(s for s in st["instructors"] if s["stage_type"] == "instructor")
    assert peer_stage["status"] == "pending"
    assert (await api("PUT", f"/grading/sheets/{sid}/entries", "fac1", json={"entries": []})).status_code == 409        # locked once submitted
    # who may not act
    for who, codes in (("fac3", (403, 404)), ("fac1", (403,)), ("hod1", (409,)), ("hod2", (404, 403, 409)), ("incv", (409,)), ("coe", (409,)), ("dpgs", (404,)), ("adm", (403, 409)), ("s1", (404, 403))):
        r = await api("POST", f"/grading/sheets/{sid}/approve", who)
        assert r.status_code in codes, (who, r.status_code, r.text)
    assert (await api("GET", f"/grading/sheets/{sid}", "dpgs")).status_code == 404                                       # DPGS has no role in the UG workflow
    r = await api("POST", f"/grading/sheets/{sid}/approve", "fac2")                                                      # the designated peer approves within 24 hours
    assert r.status_code == 200 and r.json()["status"] == "hod_pending", r.text                                          # proceeds immediately to the HOD
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "hod2")).status_code in (403, 404)                       # another department's HOD
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "incv")).status_code == 409                              # the HOD is mandatory
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "hod1")).json()["status"] == "incharge_pending"
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "incf")).status_code == 404                              # the Fishery Incharge has no scope over a Veterinary programme
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "coe")).status_code == 409                              # the Incharge is mandatory
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "incv")).json()["status"] == "coe_pending"
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "fac1")).status_code == 403
    assert await H.scalar("select count(*) from ams_notifications where user_id = :u and title like 'UG gradesheet awaiting external theory marks'", u=W["u"]["coe"]) >= 1


async def t_only_the_coe_enters_theory_marks_and_finalises_only_when_complete():
    sid = W["sheet"]["c1"]
    one = {"entries": [{"student_id": uid("s1"), "th1": 100, "th2": 100}]}
    for who in ("fac1", "fac2", "hod1", "incv", "adm", "dpgs", "s1"):
        assert (await api("PUT", f"/ug/gradesheets/{sid}/theory-marks", who, json=one)).status_code == 403, who
    assert (await api("PUT", f"/ug/gradesheets/{sid}/theory-marks", "coe", json={"entries": [{"student_id": uid("s1"), "th1": 101, "th2": 5}]})).status_code == 400
    assert (await api("PUT", f"/ug/gradesheets/{sid}/theory-marks", "coe", json={"entries": [{"student_id": uid("s4"), "th1": 5, "th2": 5}]})).status_code == 400   # not on this sheet
    assert (await api("PUT", f"/ug/gradesheets/{sid}/theory-marks", "coe", json=one)).status_code == 200
    r = await api("POST", f"/grading/sheets/{sid}/approve", "coe")
    assert r.status_code == 409 and "missing" in r.json()["detail"], r.text                                              # s2 and s3 still lack their theory papers
    th = {"entries": [{"student_id": uid("s2"), "th1": 100, "th2": 100}, {"student_id": uid("s3"), "th1": 0, "th2": 0}]}
    assert (await api("PUT", f"/ug/gradesheets/{sid}/theory-marks", "coe", json=th)).status_code == 200
    r = await api("POST", f"/grading/sheets/{sid}/approve", "coe")
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text
    d = await sheet_detail(sid, "coe")
    assert d["is_locked"] is True
    assert (await api("PUT", f"/ug/gradesheets/{sid}/theory-marks", "coe", json=one)).status_code == 409                # locked after finalisation
    rows = {r[0]: tuple(r[1:]) for r in (await H.sql(
        "select e.student_id, o.internal_20, o.practical_40, o.theory_60, o.total_100, o.practical_pass, o.theory_pass, o.course_pass "
        "from ams_ug_entry_outcomes o join ams_grade_entries e on e.id = o.entry_id where e.sheet_id = :s", s=sid)).all()}
    from decimal import Decimal as D
    assert rows[W["u"]["s1"]] == (D(20), D(40), D(60), D(100), True, True, True)                                       # full marks
    assert rows[W["u"]["s2"]] == (D(20), D(18), D(60), D(78), False, True, False)                                       # 78/100 but practical 18/40: fails
    assert rows[W["u"]["s3"]] == (D(20), D(40), D(20), D(60), True, False, False)                                       # aggregate 60 but theory 20/60: fails
    assert await audit_count("ug.theory.marks_saved", sid) == 2 and await audit_count("ug.gradesheet.approve", sid) == 4
    assert d["entries"][0]["grade_letter"] is None


async def t_a_course_with_no_eligible_second_teacher_goes_to_the_hod_with_an_audited_rule():
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["c2"]})
    sid = W["sheet"]["c2"] = r.json()["id"]
    assert (await fill(sid, {k: ((30, 30, 0), (20, 20)) for k in ("s1", "s2", "s3")})).status_code == 200
    r = await api("POST", f"/grading/sheets/{sid}/submit", "fac1")
    assert r.status_code == 200 and r.json()["status"] == "hod_pending" and r.json()["instructor_deadline_at"] is None, r.text
    assert await audit_count("ug.gradesheet.peer_skipped_no_eligible_peer", sid) == 1
    stages = [s["stage_type"] for s in (await api("GET", f"/grading/sheets/{sid}/approvals", "fac1")).json()["cycles"][-1]["stages"]]
    assert stages == ["creator", "hod", "incharge", "coe"]
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "incv")).status_code == 409                              # the HOD is still mandatory
    await finish_chain(sid, {k: (100, 100) for k in ("s1", "s2", "s3")})


async def t_peer_timeout_forwards_to_the_hod_never_past_it():
    r = await api("POST", "/grading/sheets", "fac2", json={"offering_id": W["off"]["c3"]})      # creator fac2 -> the designated peer is the Leader (fac1)
    sid = W["sheet"]["c3"] = r.json()["id"]
    assert (await api("PUT", f"/grading/sheets/{sid}/entries", "fac2", json={"entries": [{"student_id": uid("s4"), "component_marks": teacher_marks((20, 20, 20), (15, 15)), "attendance_percent": 85}]})).status_code == 200
    t0 = REAL_NOW()
    flow.now = lambda: t0
    try:
        r = await api("POST", f"/grading/sheets/{sid}/submit", "fac2")
        assert r.status_code == 200 and r.json()["status"] == "instructor_pending"
        peer = next(s for s in (await api("GET", f"/grading/sheets/{sid}/approvals", "fac2")).json()["cycles"][-1]["stages"] if s["stage_type"] == "instructor")
        assert peer["name"] and peer["status"] == "pending"
        assert await H.scalar("select count(*) from ams_gradesheet_stages where stage_type = 'instructor' and assigned_user_id = :u and cycle_id in (select id from ams_gradesheet_cycles where sheet_id = :s)", u=W["u"]["fac1"], s=sid) == 1
        flow.now = lambda: t0 + timedelta(hours=23, minutes=59)
        assert (await sheet_detail(sid, "hod1"))["status"] == "instructor_pending"                                       # still inside the 24 hours
        flow.now = lambda: t0 + timedelta(hours=24, minutes=1)
        d = await sheet_detail(sid, "hod1")                                                                              # lazily applied on read
        assert d["status"] == "hod_pending", d["status"]
        stages = (await api("GET", f"/grading/sheets/{sid}/approvals", "fac2")).json()["cycles"][-1]["stages"]
        by = {s["stage_type"]: s for s in stages}
        assert by["instructor"]["status"] == "deemed_approved" and by["instructor"]["is_deemed"] and by["hod"]["status"] == "pending" and by["incharge"]["status"] == "pending" and by["coe"]["status"] == "pending"
        assert (await api("POST", f"/grading/sheets/{sid}/approve", "incv")).status_code == 409                          # the timeout never bypasses the HOD
        assert (await api("POST", f"/grading/sheets/{sid}/approve", "coe")).status_code == 409
        assert await audit_count("ug.gradesheet.peer_timeout_forwarded", sid) == 1
        assert await H.scalar("select count(*) from ams_notifications where user_id = :u and title = 'Gradesheet forwarded to HOD'", u=W["u"]["fac2"]) == 1
        assert (await sheet_detail(sid, "hod1"))["status"] == "hod_pending" and await audit_count("ug.gradesheet.peer_timeout_forwarded", sid) == 1       # idempotent
        assert (await api("POST", f"/grading/sheets/{sid}/approve", "hod1")).json()["status"] == "incharge_pending"
    finally:
        flow.now = REAL_NOW


async def t_the_sweeper_applies_the_same_rule_and_is_idempotent():
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["c4"]})
    sid = W["sheet"]["c4"] = r.json()["id"]
    assert (await api("PUT", f"/grading/sheets/{sid}/entries", "fac1", json={"entries": [{"student_id": uid("s4"), "component_marks": teacher_marks((20, 20, 20), (15, 15)), "attendance_percent": 85}]})).status_code == 200
    flow.now = lambda: REAL_NOW() - timedelta(hours=30)
    try:
        assert (await api("POST", f"/grading/sheets/{sid}/submit", "fac1")).status_code == 200
    finally:
        flow.now = REAL_NOW
    async with H.AsyncSessionLocal() as db:
        assert await flow.sweep_overdue(db, [uuid_(sid)]) == 1
    async with H.AsyncSessionLocal() as db:
        assert await flow.sweep_overdue(db, [uuid_(sid)]) == 0
    assert await H.scalar("select status from ams_grade_sheets where id = :s", s=sid) == "hod_pending"
    assert await audit_count("ug.gradesheet.peer_timeout_forwarded", sid) == 1
    assert await H.scalar("select count(*) from ams_notifications where user_id = :u and title = 'UG gradesheet awaiting HOD approval'", u=W["u"]["hod1"]) >= 1


def uuid_(s):
    import uuid
    return uuid.UUID(str(s))


# ── professional-year result ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_year_result_is_withheld_when_any_course_fails_and_missing_courses_are_reported():
    body = {"calendar_id": str(W["cal"]), "program_id": str(W["pa"]), "professional_year": 1, "student_ids": [uid("s1"), uid("s2"), uid("s3")]}
    for who in ("fac1", "hod1", "incv", "adm", "s1"):
        assert (await api("POST", "/ug/results/coe/compile", who, json=body)).status_code == 403, who
    groups = (await api("GET", "/ug/results/coe/groups", "coe")).json()
    assert any(g["program_id"] == str(W["pa"]) and g["professional_year"] == 1 for g in groups)
    st = {x["student_id"]: x for x in (await api("GET", f"/ug/results/coe/students?calendar_id={W['cal']}&program_id={W['pa']}&professional_year=1", "coe")).json()}
    assert all(st[uid(k)]["ready"] and st[uid(k)]["courses_total"] == 2 for k in ("s1", "s2", "s3")) and st[uid("s2")]["failed_courses"] == 1
    r = await api("POST", "/ug/results/coe/compile", "coe", json=body)
    assert r.status_code == 200 and not r.json()["errors"], r.text
    out = {x["student_id"]: x["outcome"] for x in r.json()["compiled"]}
    assert out == {uid("s1"): "pass", uid("s2"): "withheld", uid("s3"): "withheld"}, out
    W["res"] = {x["student_id"]: x["result_id"] for x in r.json()["compiled"]}
    full = (await api("GET", f"/ug/results/{W['res'][uid('s2')]}", "coe")).json()
    assert full["outcome"] == "withheld" and len(full["courses"]) == 2 and any(c["course_pass"] is False and c["practical_pass"] is False for c in full["courses"])
    r = await api("POST", "/ug/results/coe/compile", "coe", json={**body, "professional_year": 3, "student_ids": [uid("s4")]})   # c3 / c4 (3rd Professional) are not finalised
    assert r.json()["compiled"] == [] and "pending" in r.json()["errors"][0]["detail"], r.text
    assert (await api("POST", "/ug/results/coe/compile", "coe", json={**body, "student_ids": [uid("s5")]})).json()["errors"][0]["detail"]      # another programme
    # recompiling an unpublished result bumps its version
    assert (await api("POST", "/ug/results/coe/compile", "coe", json={**body, "student_ids": [uid("s1")]})).json()["compiled"][0]["version"] == 2
    assert await audit_count("ug.result.compile") >= 4


async def t_publication_and_the_isolated_student_visibility_policy():
    res = W["res"]
    assert (await api("GET", f"/ug/results/{res[uid('s1')]}", "s1")).status_code == 404                                  # unpublished: invisible to the student
    assert (await api("GET", "/ug/results/mine", "s1")).json() == []
    assert (await api("POST", "/ug/results/coe/publish", "hod1", json={"result_ids": list(res.values())})).status_code == 403
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": list(res.values())})
    assert not r.json()["published"] and all("forwarded" in e["detail"] for e in r.json()["errors"]), r.text      # forwarding + moderation (or the Incharge's return) are mandatory
    await moderate(W["cal"], W["pa"], 1)
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": list(res.values())})
    assert not r.json()["published"] and all("Recompile" in e["detail"] for e in r.json()["errors"]), r.text                  # compiled before the Dean's approval
    assert len((await api("POST", "/ug/results/coe/compile", "coe", json={"calendar_id": str(W["cal"]), "program_id": str(W["pa"]), "professional_year": 1,
                                                                          "student_ids": list(res.keys())})).json()["compiled"]) == 3
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": list(res.values())})
    assert len(r.json()["published"]) == 3 and not r.json()["errors"], r.text
    assert (await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": [res[uid("s1")]]})).json()["errors"][0]["detail"] == "Already published."
    body = {"calendar_id": str(W["cal"]), "program_id": str(W["pa"]), "professional_year": 1, "student_ids": [uid("s1")]}
    assert "already published" in (await api("POST", "/ug/results/coe/compile", "coe", json=body)).json()["errors"][0]["detail"]      # no release / re-examination workflow yet
    assert await audit_count("ug.result.publish") == 3
    mine = lambda who: api("GET", "/ug/results/mine", who)
    ok, wh = (await mine("s1")).json()[0], (await mine("s2")).json()[0]
    assert ok["outcome"] == "pass" and len(ok["courses"]) == 2 and all("marks" not in c for c in ok["courses"])
    assert wh["outcome"] == "withheld" and wh["courses"] is None and wh["professional_year_label"] == "1st Professional"      # default policy: status shown, courses hidden
    assert (await api("GET", f"/ug/results/{res[uid('s1')]}", "s2")).status_code == 404                                  # another student's result
    # the policy is ONE switch point; the stored course results never change
    stored = await H.scalar("select count(*) from ams_ug_year_result_courses where result_id = :r", r=res[uid("s2")])
    old = (settings.UG_WITHHELD_SHOW_COURSES, settings.UG_WITHHELD_SHOW_STATUS)
    try:
        settings.UG_WITHHELD_SHOW_COURSES = True
        assert len((await mine("s2")).json()[0]["courses"]) == 2
        settings.UG_WITHHELD_SHOW_COURSES, settings.UG_WITHHELD_SHOW_STATUS = False, False
        h = (await mine("s2")).json()[0]
        assert h["outcome"] is None and h["courses"] is None and h["status"] == "published"
    finally:
        settings.UG_WITHHELD_SHOW_COURSES, settings.UG_WITHHELD_SHOW_STATUS = old
    assert await H.scalar("select count(*) from ams_ug_year_result_courses where result_id = :r", r=res[uid("s2")]) == stored == 2
    assert (await api("GET", f"/ug/results/{res[uid('s2')]}", "incv")).json()["courses"][0]["marks"]                      # staff always see everything in scope
    assert (await api("GET", f"/ug/results/{res[uid('s2')]}", "incf")).status_code == 404                                # an Incharge of another faculty
    assert (await api("GET", f"/ug/results/{res[uid('s2')]}", "fac1")).status_code == 404


# ── PG / PhD and SAP protection ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_ug_never_enters_pg_semesters_result_compilation_registration_or_sap():
    ug_sem = await H.scalar("select id from ams_semesters where calendar_id = :c and sem_type = 'ug'", c=W["cal"])
    assert ug_sem
    # a PG semester + PG offering + PG enrolment in the same academic year, to prove the PG result flow is untouched
    sems = await H.new_semesters(W["cal"])
    assert (await api("POST", "/academic/semesters", "adm", json={"calendar_id": str(W["cal"]), "name": "X", "sem_type": "ug", "start_date": "2099-01-01", "end_date": "2099-02-01"})).status_code == 400
    assert (await api("PUT", f"/academic/semesters/{ug_sem}", "adm", json={"name": "renamed"})).status_code == 400
    assert str(ug_sem) not in {s["id"] for s in (await api("GET", "/academic/semesters", "adm")).json()}
    assert str(ug_sem) not in {s["id"] for s in (await api("GET", f"/academic/calendars/{W['cal']}/semesters", "adm")).json()}
    assert str(sems["odd"]) in {s["id"] for s in (await api("GET", f"/academic/calendars/{W['cal']}/semesters", "adm")).json()}                 # PG semesters are listed as before
    sap_admin = await H.admin_token()
    lk = (await H.call("GET", f"/sap/admin/lookups/ams-semesters?calendar_id={W['cal']}", sap_admin)).json()
    assert str(ug_sem) not in {s["id"] for s in lk} and str(sems["odd"]) in {s["id"] for s in lk}                                                 # not selectable in SAP semester mapping
    # CoE semester result compilation never sees UG semesters / UG enrolments, although approved UG enrolments exist
    assert await H.scalar("select count(*) from ams_student_enrollments e join ams_course_offerings o on o.id = e.offering_id where o.semester_id = :s and e.status = 'approved'", s=ug_sem) >= 7
    assert str(ug_sem) not in {s["semester_id"] for s in (await api("GET", "/results/coe/semesters", "coe")).json()}
    assert (await api("GET", f"/results/coe/semesters/{ug_sem}/students", "coe")).status_code == 404
    r = await api("POST", "/results/coe/compile", "coe", json={"semester_id": str(ug_sem), "items": [{"student_id": uid("s1"), "result_status": "pass"}]})
    assert r.status_code == 404
    assert await H.scalar("select count(*) from ams_student_semester_results where student_id = ANY(:u)", u=[W["u"][k] for k in ("s1", "s2", "s3", "s4", "s5", "s6")]) == 0
    # a PG semester containing an offering is still listed for the CoE
    async with H.AsyncSessionLocal() as db:
        o = CourseOffering(calendar_id=W["cal"], semester_id=sems["odd"], course_id=W["course"]["cpg"], department_id=W["d1"], status="published")
        db.add(o)
        await db.flush()
        db.add(StudentEnrollment(student_id=W["u"]["spg"], offering_id=o.id, status="approved"))
        await db.commit()
    assert str(sems["odd"]) in {s["semester_id"] for s in (await api("GET", "/results/coe/semesters", "coe")).json()}
    # academic standing / SAP gate: UG is not applicable and never blocked, even with both enforcement flags on
    from app.core import academic_standing as AS
    async with H.AsyncSessionLocal() as db:
        s = await AS.compute_standing(db, W["u"]["s1"], sems["odd"], 1)
        assert s.state == "not_applicable", s
        with Enforced():
            u = await db.get(User, W["u"]["s1"])
            u.active_role = UserRole.STUDENT
            await ams_gate.enforce(db, u, ug_sem)                      # no exception: a UG student is never gated by SAP
    assert (await api("GET", "/enrollment/sap-gate", "s1")).status_code == 200


async def t_every_ug_action_is_audited_and_scoped():
    seen = {r[0] for r in (await H.sql("select distinct action from ams_audit_logs where action like 'ug.%'")).all()}
    need = {"ug.year.assign", "ug.offering.create", "ug.offering.publish_enrol", "ug.offering.sync_enrol", "ug.gradesheet.create", "ug.gradesheet.marks_saved", "ug.gradesheet.submit",
            "ug.gradesheet.approve", "ug.gradesheet.peer_skipped_no_eligible_peer", "ug.gradesheet.peer_timeout_forwarded", "ug.theory.marks_saved", "ug.result.compile", "ug.result.publish"}
    assert need <= seen, need - seen
    assert (await api("GET", "/ug/programmes", "s1")).status_code == 403
    assert {p["id"] for p in (await api("GET", "/ug/programmes", "incv")).json()} >= {str(W["pa"])} and str(W["pb"]) not in {p["id"] for p in (await api("GET", "/ug/programmes", "incv")).json()}
    assert (await api("GET", "/ug/students", "hod1")).status_code == 403
    # a revert returns the UG gradesheet to its teacher (audited)
    assert await H.scalar("select status from ams_grade_sheets where id = :s", s=W["sheet"]["c3"]) == "incharge_pending"
    r = await api("POST", f"/grading/sheets/{W['sheet']['c3']}/revert", "incv", json={"remark": "ZZTEST please recheck"})
    assert r.status_code == 200 and (await sheet_detail(W["sheet"]["c3"], "fac2"))["status"] == "reverted"
    assert await audit_count("ug.gradesheet.revert", W["sheet"]["c3"]) == 1
    assert (await api("PUT", f"/grading/sheets/{W['sheet']['c3']}/entries", "fac2", json={"entries": [{"student_id": uid("s4"), "component_marks": {"it1": 25}}]})).status_code == 200


async def t_a_configurable_practical_maximum_scales_through_the_whole_chain():
    async with H.AsyncSessionLocal() as db:
        c = Course(course_number=f"ZZU{H.TAG}cm", title="ZZTEST UG course cm", department_id=W["d1"], credit_theory=2, credit_practical=1, course_type="both", program_level="UG", category="core", credit_type="credit")
        db.add(c)
        await db.commit()
        W["course"]["cm"] = c.id
    assert (await offer("cm", "cm", year=3)).status_code == 201
    assert (await api("PATCH", f"/courses/offerings/{W['off']['cm']}/status?status=published", "hod1")).status_code == 200
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"]["cm"], "ug_practical_max": 50})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    d = await sheet_detail(sid, "fac1")
    assert d["ug"]["practical_max"] == {"pr1": 50, "pr2": 50} and [c["max_marks"] for c in d["structure"]["components"]][3:5] == [50, 50]
    assert (await fill(sid, {"s4": ((30, 30, 30), (51, 10))})).status_code == 400                       # above the configured raw maximum
    assert (await fill(sid, {"s4": ((30, 30, 30), (25, 24))})).status_code == 200                       # 25/50 -> 10, 24/50 -> 9.6 : practical 19.6 / 40 = fail
    assert (await api("POST", f"/grading/sheets/{sid}/submit", "fac1")).status_code == 200
    await finish_chain(sid, {"s4": (100, 100)}, peer="fac2", off="cm")
    row = (await H.sql("select practical_40, practical_pass, theory_pass, course_pass, total_100 from ams_ug_entry_outcomes o join ams_grade_entries e on e.id = o.entry_id where e.sheet_id = :s", s=sid)).one()
    assert (str(row[0]), row[1], row[2], row[3], str(row[4])) == ("19.600000", False, True, False, "79.600000"), tuple(row)   # a high aggregate (79.6) never compensates 19.6 < 20


async def t_teacher_set_internal_theory_maxima_and_theory_pass_scale_through_the_chain():
    async with H.AsyncSessionLocal() as db:
        c = Course(course_number=f"ZZU{H.TAG}ct", title="ZZTEST UG course ct", department_id=W["d1"], credit_theory=2, credit_practical=1, course_type="both", program_level="UG", category="core", credit_type="credit")
        db.add(c)
        await db.commit()
        W["course"]["ct"] = c.id
    assert (await offer("ct", "ct", year=3)).status_code == 201
    assert (await api("PATCH", f"/courses/offerings/{W['off']['ct']}/status?status=published", "hod1")).status_code == 200
    off = W["off"]["ct"]
    for bad in ({"ug_internal_max": 0}, {"ug_theory_max": -1}, {"ug_theory_pass_marks": 61}, {"ug_theory_pass_marks": 0}):
        r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": off, **bad})
        assert r.status_code == 400, (bad, r.status_code, r.text)
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": off, "ug_internal_max": 50, "ug_theory_max": 80, "ug_theory_pass_marks": 32})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    d = await sheet_detail(sid, "fac1")
    assert d["ug"]["raw_max"] == {"it1": 50, "it2": 50, "it3": 50, "pr1": 20, "pr2": 20, "th1": 80, "th2": 80} and d["ug"]["theory_pass_marks"] == 32, d["ug"]
    assert (await fill(sid, {"s4": ((51, 50, 0), (20, 20))})).status_code == 400                       # above the teacher's internal maximum
    assert (await fill(sid, {"s4": ((50, 50, 0), (20, 20))})).status_code == 200                       # best two 10 + 10 = 20
    assert (await api("POST", f"/grading/sheets/{sid}/submit", "fac1")).status_code == 200
    for who in ("fac2", "hod1", "incv"):
        assert (await api("POST", f"/grading/sheets/{sid}/approve", who)).status_code == 200, who
    r = await api("PUT", f"/ug/gradesheets/{sid}/theory-marks", "coe", json={"entries": [{"student_id": uid("s4"), "th1": 81, "th2": 0}]})
    assert r.status_code == 400, r.text                                                                 # above the theory paper maximum (80)
    r = await api("PUT", f"/ug/gradesheets/{sid}/theory-marks", "coe", json={"entries": [{"student_id": uid("s4"), "th1": 40, "th2": 0}]})
    assert r.status_code == 200, r.text
    r = await api("POST", f"/grading/sheets/{sid}/approve", "coe")
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text
    row = (await H.sql("select theory_60, theory_pass, practical_pass, course_pass from ams_ug_entry_outcomes o join ams_grade_entries e on e.id = o.entry_id where e.sheet_id = :s", s=sid)).one()
    assert (str(row[0]), row[1], row[2], row[3]) == ("30.000000", False, True, False), tuple(row)      # 20 + 40/80 x 20 = 30 < the teacher's 32: theory fails


TESTS = [
    ("world: calendar, departments, UG / PG programmes, staff and students", t_a_world),
    ("schema at head 0076; existing gradesheets stay `standard`", t_schema_is_at_head_and_existing_gradesheets_stay_standard),
    ("professional-year assignment: explicit, years 1-4 only, scoped, changeable by an administrator, audited", t_professional_year_assignment_is_explicit_scoped_and_audited),
    ("UG offering rules: programme + professional year, one UG session per academic year, department scope", t_ug_offering_rules),
    ("publishing enrols eligible students automatically; idempotent; nothing deleted; capacity ignored", t_publishing_enrols_eligible_students_automatically_and_idempotently),
    ("a student assigned after publication is enrolled into the published offerings of the year", t_a_student_assigned_after_publication_is_enrolled_into_the_published_offerings_of_the_year),
    ("UG students have no course selection or registration (both endpoints refuse)", t_ug_students_have_no_course_selection_or_registration),
    ("UG gradesheet: fixed components, configurable practical maximum, one structure, audited creation", t_ug_gradesheet_has_fixed_components_and_never_a_pg_grade),
    ("mark entry: teacher codes only, ranges, no absence; no PG grade / points / percentage on UG entries", t_mark_entry_rules_and_no_pg_grade_on_ug_entries),
    ("approval: peer -> HOD -> Incharge -> CoE; no DPGS; scope and order enforced", t_approval_sequence_peer_hod_incharge_coe_with_no_dpgs),
    ("only the CoE enters theory marks; finalising needs every theory paper; outcomes use the independent thresholds", t_only_the_coe_enters_theory_marks_and_finalises_only_when_complete),
    ("no eligible second teacher: straight to the HOD, explicit audited rule", t_a_course_with_no_eligible_second_teacher_goes_to_the_hod_with_an_audited_rule),
    ("24-hour timeout forwards to the HOD only (HOD / Incharge / CoE stay mandatory), audited, idempotent", t_peer_timeout_forwards_to_the_hod_never_past_it),
    ("the sweeper applies the same rule and is idempotent", t_the_sweeper_applies_the_same_rule_and_is_idempotent),
    ("year result: withheld when any course fails; pending courses reported; recompile bumps the version", t_year_result_is_withheld_when_any_course_fails_and_missing_courses_are_reported),
    ("publication; student visibility is one isolated policy; stored course results unchanged", t_publication_and_the_isolated_student_visibility_policy),
    ("PG/PhD and SAP protection: semesters, lists, result compilation, registration, standing, gate", t_ug_never_enters_pg_semesters_result_compilation_registration_or_sap),
    ("audit coverage, role scope and revert", t_every_ug_action_is_audited_and_scoped),
    ("a configured practical raw maximum (50) scales through marks entry, approval and the outcome", t_a_configurable_practical_maximum_scales_through_the_whole_chain),
    ("teacher-set internal / theory paper maxima and theory pass mark: validated, enforced at entry, used for the outcome", t_teacher_set_internal_theory_maxima_and_theory_pass_scale_through_the_chain),
]

if __name__ == "__main__":
    entry("UG professional-year workflow", TESTS, world=False, level="UG")
