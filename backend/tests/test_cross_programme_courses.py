"""Cross-programme course enrollment (BUSINESS_LOGIC.md AY): a PhD student sees and takes PG (Master's) courses as well
as PhD courses; a Master's student never gets PhD-only courses; UG stays UG-only. Applies to Course Registration AND
the PPW course list / add-course.

    cd backend && .venv/bin/python -m tests.run_on_disposable tests.test_cross_programme_courses
"""
import asyncio
import hashlib
import sys
import uuid
from datetime import date

import httpx
from sqlalchemy import delete, func, select, text

from app.core.config import settings
from app.core.security import create_access_token
from app.core.student_scope import course_open_to_student_level
from app.db.base import AsyncSessionLocal
from app.main import app
from app.models.course import Course, CourseOffering
from app.models.enrollment import CourseRegistration, StudentEnrollment
from app.models.ppw import Ppw
from app.models.academic import Semester
from app.models.research import AdvisoryCommittee, CommitteeMember
from app.models.user import Department, Program, RefreshToken, User, UserRole, UserRoleAssignment

_TAG = uuid.uuid4().hex[:6]
_DEVICE = "ZZTEST-xprog"
U: dict = {}
TOK: dict = {}
S: dict = {}
OFF: dict = {}
PASSED: list = []
FAILED: list = []


def record(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name if ok else (name, detail))
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


async def _call(method, url, token, **kw) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120) as c:
        return await c.request(method, f"/api/v1{url}", headers={"Authorization": f"Bearer {token}"}, **kw)


async def _mk_user(key, role, dept, *, program=None, roll=None):
    st = role == UserRole.STUDENT
    async with AsyncSessionLocal() as db:
        u = User(email=f"zztest_xp_{key}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name=f"XP{key.upper()}", role=role, department_id=dept.id,
                 program_id=program.id if program else None, student_roll=roll, mobile="9876543210", gender="Male", is_active=True, is_verified=True,
                 date_of_birth=date(2000, 1, 1) if st else None, father_name="ZZ Father" if st else None, address="ZZ Address" if st else None)
        db.add(u)
        await db.flush()
        U[key] = u.id
        if not st:
            db.add(UserRoleAssignment(user_id=u.id, role=role, department_id=dept.id))
        rt = uuid.uuid4()
        db.add(RefreshToken(id=rt, user_id=u.id, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(), device_info=_DEVICE))
        await db.commit()
    TOK[key] = create_access_token(str(U[key]), {"sid": str(rt)})


async def _setup():
    settings.ENVIRONMENT = "development"
    async with AsyncSessionLocal() as db:
        d = (await db.execute(select(Department).where(Department.code != "LPM").order_by(Department.code).limit(1))).scalar_one()
        progs = {}
        for lv in ("UG", "PG", "PhD"):
            pr = (await db.execute(select(Program).where(Program.level == lv).limit(1))).scalars().first()
            if pr is None:                      # a freshly cloned / empty database has no programme of this level: create a disposable one (removed in _teardown)
                pr = Program(name=f"ZZTEST XP {lv} {_TAG}", code=f"ZZXP{lv}{_TAG}"[:20], level=lv, faculty="Veterinary", duration_years=2, is_active=True)
                db.add(pr)
                await db.flush()
                S.setdefault("made_programs", []).append(pr.id)
            progs[lv] = pr
        await db.commit()
        S["sem"] = (await db.execute(select(Semester).limit(1))).scalars().first()
        admin = (await db.execute(select(User.id).where(User.role == UserRole.SUPER_ADMIN).limit(1))).scalar_one()
    await _mk_user("ma", UserRole.FACULTY, d)
    for lv in ("UG", "PG", "PhD"):
        await _mk_user(lv, UserRole.STUDENT, d, program=progs[lv], roll=f"ZZXP-{lv}-{_TAG}")
    async with AsyncSessionLocal() as db:
        for lv in ("UG", "PG", "PhD"):
            c = AdvisoryCommittee(student_id=U[lv], research_title="ZZTEST", status="members_pending")
            db.add(c)
            await db.flush()
            db.add(CommitteeMember(committee_id=c.id, faculty_id=U["ma"], role="major_advisor", accepted=True))
            course = Course(course_number=f"ZZXP{lv}-{_TAG}", title=f"ZZTEST {lv} course", department_id=d.id, program_level=lv, category="core", created_by=admin)
            db.add(course)
            await db.flush()
            S[f"course_{lv}"] = course.id
            # a UG course is offered to a UG programme and professional year (UG visibility follows the student's programme, never a department)
            ug = {"ug_program_id": progs["UG"].id, "professional_year": 1} if lv == "UG" else {}
            o = CourseOffering(calendar_id=S["sem"].calendar_id, semester_id=S["sem"].id, course_id=course.id, department_id=d.id, status="published", max_enrollment=10, created_by=admin, **ug)
            db.add(o)
            await db.flush()
            OFF[lv] = o.id
        await db.commit()


async def _teardown():
    async with AsyncSessionLocal() as db:
        uids = select(User.id).where(User.email.like(f"%{_TAG}@%"))
        oids = list(OFF.values()) or [uuid.uuid4()]
        await db.execute(delete(StudentEnrollment).where(StudentEnrollment.offering_id.in_(oids)))
        await db.execute(delete(CourseRegistration).where(CourseRegistration.student_id.in_(uids)))
        await db.execute(delete(Ppw).where(Ppw.student_id.in_(uids)))   # its courses cascade
        await db.execute(delete(CourseOffering).where(CourseOffering.id.in_(oids)))
        await db.execute(delete(Course).where(Course.id.in_([v for k, v in S.items() if k.startswith("course_")] or [uuid.uuid4()])))
        cids = select(AdvisoryCommittee.id).where(AdvisoryCommittee.student_id.in_(uids))
        await db.execute(delete(CommitteeMember).where(CommitteeMember.committee_id.in_(cids)))
        await db.execute(delete(AdvisoryCommittee).where(AdvisoryCommittee.student_id.in_(uids)))
        await db.execute(delete(RefreshToken).where(RefreshToken.device_info == _DEVICE))
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(uids)))
        await db.execute(delete(User).where(User.email.like(f"%{_TAG}@%")))
        if S.get("made_programs"):
            await db.execute(delete(Program).where(Program.id.in_(S["made_programs"])))
        await db.commit()


async def _visible(who) -> set:
    r = await _call("GET", "/courses/offerings/all", TOK[who], params={"calendar_id": str(S["sem"].calendar_id), "semester_id": str(S["sem"].id)})
    assert r.status_code == 200, r.text
    return {lv for lv in ("UG", "PG", "PhD") if any(x["course_number"] == f"ZZXP{lv}-{_TAG}" for x in r.json())}


def _register(who, *levels):
    return _call("POST", "/enrollment/register", TOK[who], json={
        "calendar_id": str(S["sem"].calendar_id), "semester_id": str(S["sem"].id), "offering_ids": [str(OFF[lv]) for lv in levels]})


async def t_helper():
    assert course_open_to_student_level("PG", "PhD") and course_open_to_student_level("PhD", "PhD")
    assert not course_open_to_student_level("UG", "PhD") and not course_open_to_student_level("PhD", "PG")
    assert course_open_to_student_level("PG", "PG") and course_open_to_student_level("UG", "UG") and not course_open_to_student_level("PG", "UG")
    assert not course_open_to_student_level(None, "PhD") and not course_open_to_student_level("PG", None)


async def t_visibility():
    assert await _visible("PhD") == {"PG", "PhD"}, "PhD sees Master's and PhD courses, not UG"
    assert await _visible("PG") == {"PG"}, "a Master's student never sees PhD-only courses"
    assert await _visible("UG") == {"UG"}


async def t_enrollment():
    r = await _register("PG", "PhD")
    assert r.status_code == 403, ("Master's student cannot register for a PhD-only course", r.status_code, r.text)
    r = await _register("PhD", "UG")
    assert r.status_code == 403, ("PhD student cannot register for a UG course", r.status_code, r.text)
    r = await _register("PhD", "PG")
    assert r.status_code == 201, ("PhD student registers for a Master's course", r.status_code, r.text)
    r = await _register("PhD", "PhD")
    assert r.status_code == 201, ("...and for a PhD course (added to the same registration)", r.status_code, r.text)
    r = await _register("PG", "PG")
    assert r.status_code == 201, ("Master's student still registers for Master's courses", r.status_code, r.text)
    async with AsyncSessionLocal() as db:
        n = (await db.execute(select(func.count()).select_from(StudentEnrollment).where(
            StudentEnrollment.student_id == U["PhD"], StudentEnrollment.offering_id.in_([OFF["PG"], OFF["PhD"]])))).scalar_one()
    assert n == 2


async def t_ppw():
    def ids(r):
        assert r.status_code == 200, r.text
        return {lv for lv in ("UG", "PG", "PhD") if any(x["course_number"] == f"ZZXP{lv}-{_TAG}" for x in r.json())}
    listing = lambda who: _call("GET", "/ppw/available-courses", TOK[who], params={"classification": "major"})  # noqa: E731
    assert ids(await listing("PhD")) == {"PG", "PhD"}, "PPW list: a PhD student sees Master's and PhD courses"
    assert ids(await listing("PG")) == {"PG"}, "PPW list: a Master's student never sees PhD-only courses"
    assert all(x["program_level"] for x in (await listing("PhD")).json()), "each course carries its level (for the tabs)"
    pid = {}
    for who in ("PhD", "PG"):
        r = await _call("POST", "/ppw", TOK[who])
        assert r.status_code == 201, r.text
        pid[who] = r.json()["id"]
    add = lambda who, lv: _call("POST", f"/ppw/{pid[who]}/courses", TOK[who], json={"course_id": str(S[f"course_{lv}"]), "classification": "major"})  # noqa: E731
    assert (await add("PhD", "PG")).status_code == 201, "PhD student adds a Master's course to the PPW"
    assert (await add("PhD", "PhD")).status_code == 201
    assert (await add("PhD", "UG")).status_code == 403
    assert (await add("PG", "PhD")).status_code == 403, "Master's student cannot add a PhD-only course"


async def main():
    async with AsyncSessionLocal() as db:
        if (await db.execute(text("select count(*) from ams_semesters"))).scalar_one() == 0:
            print("STOP: needs at least one Semester in the database.")
            sys.exit(2)
    await _setup()
    try:
        for name, fn in {
            "HELPER: PhD -> PG + PhD; PG -> PG; UG -> UG; PG never PhD": t_helper,
            "COURSE LIST: PhD sees PG + PhD, Master's never PhD-only, UG only UG": t_visibility,
            "REGISTER: Master's -> PhD course 403; PhD -> UG 403; PhD -> PG and PhD 201; Master's -> PG 201": t_enrollment,
            "PPW: PhD sees + adds Master's and PhD courses; Master's never PhD-only; UG closed": t_ppw,
        }.items():
            try:
                await fn()
                record(name, True)
            except Exception as e:  # noqa: BLE001
                record(name, False, f"{type(e).__name__}: {e}")
    finally:
        await _teardown()
        async with AsyncSessionLocal() as db:
            left = (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"%{_TAG}@%")))).scalar_one()
        record("cleanup", left == 0, str(left))
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
