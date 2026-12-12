"""Standalone HTTP-level tests: a course offering may be taught by faculty of OTHER departments when the HOD ticks "include faculty from other departments".

    cd backend && .venv/Scripts/python.exe -m tests.run_on_disposable tests.test_offering_other_department_faculty

Covers: the department rule unchanged with the flag off; the flag only widens it to ACTIVE faculty of some department; faculty already on the offering stay valid
without the flag; the short email goes to the HOD(s) of the faculty member's own department only (once); the audit entry; the faculty search endpoint (roles, minimum
search length, fields); and that grading access follows the OFFERING (instructor row + the offering's department HOD), not the faculty member's department.
"""
import asyncio
import hashlib
import sys
import uuid
from datetime import date
from types import SimpleNamespace

import httpx
from sqlalchemy import delete, func, select

from app.api.v1.endpoints import grading
from app.core.security import create_access_token
from app.db.base import AsyncSessionLocal
from app.main import app
from app.models.academic import AcademicCalendar, Semester
from app.models.audit import AuditLog
from app.models.course import Course, CourseOffering, OfferingFaculty
from app.models.email_outbox import EmailOutbox
from app.models.user import Department, RefreshToken, User, UserRole, UserRoleAssignment

_TAG = uuid.uuid4().hex[:6]
_PFX = "zztest_ood_"
PASSED: list[str] = []
FAILED: list[tuple[str, str]] = []
U: dict[str, uuid.UUID] = {}
TOK: dict[str, str] = {}
S: dict = {}


def record(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name if ok else (name, detail))
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" - {detail}" if detail and not ok else ""))


async def _call(method, url, token, **kw) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120) as c:
        return await c.request(method, f"/api/v1{url}", headers=headers, **kw)


async def _mk(key, role, dept, *, active=True, extra_faculty_in=None):
    async with AsyncSessionLocal() as db:
        u = User(email=f"{_PFX}{key}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name=f"OOD{key.upper()}{_TAG}", role=role,
                 department_id=dept.id if dept else None, is_active=active, is_verified=True)
        db.add(u)
        await db.flush()
        U[key] = u.id
        a = UserRoleAssignment(user_id=u.id, role=role, department_id=dept.id if dept and role in (UserRole.HOD, UserRole.FACULTY) else None)
        db.add(a)
        await db.flush()
        rt = uuid.uuid4()
        db.add(RefreshToken(id=rt, user_id=u.id, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(), device_info="ZZTEST-ood", active_role_assignment_id=a.id))
        await db.commit()
    TOK[key] = create_access_token(str(u.id), {"sid": str(rt)})


async def _setup():
    async with AsyncSessionLocal() as db:
        d1 = Department(name=f"ZZTEST OOD Dept1 {_TAG}", code=f"ZO1{_TAG}"[:20], stream="veterinary")
        d2 = Department(name=f"ZZTEST OOD Dept2 {_TAG}", code=f"ZO2{_TAG}"[:20], stream="veterinary")
        cal = AcademicCalendar(name=f"ZZTEST OOD {_TAG}", academic_year="2099-00", start_date=date(2099, 1, 1), end_date=date(2099, 12, 31), status="active")
        db.add_all([d1, d2, cal])
        await db.flush()
        sem = Semester(calendar_id=cal.id, name=f"ZZTEST OOD Sem {_TAG}", sem_type="odd", start_date=date(2099, 1, 1), end_date=date(2099, 6, 30), status="active")
        db.add(sem)
        await db.commit()
        S.update(D1=d1, D2=d2, CAL=cal, SEM=sem)
    await _mk("sa", UserRole.SUPER_ADMIN, None)
    await _mk("hod1", UserRole.HOD, d1)
    await _mk("hod2", UserRole.HOD, d2)
    await _mk("f1", UserRole.FACULTY, d1)
    await _mk("f1b", UserRole.FACULTY, d1)
    await _mk("f2", UserRole.FACULTY, d2)
    await _mk("f2b", UserRole.FACULTY, d2)
    await _mk("f2off", UserRole.FACULTY, d2, active=False)         # inactive: never assignable
    await _mk("hodnf", UserRole.HOD, d1)                            # a second HOD of the OFFERING department with no Faculty assignment: not faculty
    async with AsyncSessionLocal() as db:
        c = Course(course_number=f"ZZOOD-{_TAG}", title="ZZTEST Other Department Course", department_id=d1.id, program_level="PG", category="core", created_by=U["sa"])
        db.add(c)
        await db.commit()
        S["COURSE"] = c.id


async def _teardown():
    async with AsyncSessionLocal() as db:
        oids = select(CourseOffering.id).where(CourseOffering.course_id == S.get("COURSE", uuid.uuid4()))
        ids = list(U.values())
        await db.execute(delete(AuditLog).where(AuditLog.action == "offering.faculty.other_department", AuditLog.entity_id.in_([str(o) for o in (await db.execute(oids)).scalars().all()])))
        await db.execute(delete(OfferingFaculty).where(OfferingFaculty.offering_id.in_(oids)))
        await db.execute(delete(CourseOffering).where(CourseOffering.course_id == S.get("COURSE", uuid.uuid4())))
        await db.execute(delete(Course).where(Course.id == S.get("COURSE", uuid.uuid4())))
        await db.execute(delete(EmailOutbox).where(EmailOutbox.recipient.like(f"{_PFX}%")))
        await db.execute(delete(RefreshToken).where(RefreshToken.user_id.in_(ids)))
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(ids)))
        await db.execute(delete(User).where(User.email.like(f"{_PFX}%")))
        await db.execute(delete(Semester).where(Semester.name.like("ZZTEST OOD%")))
        await db.execute(delete(AcademicCalendar).where(AcademicCalendar.name.like("ZZTEST OOD%")))
        await db.execute(delete(Department).where(Department.name.like("ZZTEST OOD%")))
        await db.commit()


def _body(faculty, leader=None, allow=False, section=None):
    b = {"calendar_id": str(S["CAL"].id), "semester_id": str(S["SEM"].id), "course_id": str(S["COURSE"]), "department_id": str(S["D1"].id),
         "faculty_ids": [str(U[k]) for k in faculty], "leader_id": str(U[leader or faculty[0]]), "section": section, "allow_other_departments": allow}
    return b


async def _emails(to_key=None):
    async with AsyncSessionLocal() as db:
        q = select(EmailOutbox).where(EmailOutbox.recipient.like(f"{_PFX}%"), EmailOutbox.subject.like("Faculty assigned to another department%"))
        rows = (await db.execute(q)).scalars().all()
    return [r for r in rows if to_key is None or r.recipient == f"{_PFX}{to_key}_{_TAG}@avfu.ac.in"]


async def _faculty_of(offering_id):
    async with AsyncSessionLocal() as db:
        return {r for r in (await db.execute(select(OfferingFaculty.faculty_id).where(OfferingFaculty.offering_id == offering_id))).scalars().all()}


# ── tests ────────────────────────────────────────────────────────────────────

async def t_flag_off_keeps_the_department_rule():
    r = await _call("POST", "/courses/offerings", TOK["hod1"], json=_body(["f1", "f2"], leader="f1", section="A"))
    assert r.status_code == 403, r.text                                    # another department's faculty, flag off
    r = await _call("POST", "/courses/offerings", TOK["hod1"], json=_body(["f1"], section="A"))
    assert r.status_code == 201, r.text                                    # own department: unchanged
    S["OFF_A"] = uuid.UUID(r.json()["id"])
    assert await _emails() == [], "no email for an own-department assignment"


async def t_flag_on_allows_only_active_faculty_of_some_department():
    for bad in ("f2off", "hodnf"):                                      # inactive; HOD with no Faculty assignment
        r = await _call("POST", "/courses/offerings", TOK["hod1"], json=_body(["f1", bad], leader="f1", allow=True, section="B"))
        assert r.status_code == 403, (bad, r.text)
    r = await _call("POST", "/courses/offerings", TOK["hod1"], json=_body(["f1", "f2"], leader="f1", allow=True, section="B"))
    assert r.status_code == 201, r.text
    S["OFF_B"] = uuid.UUID(r.json()["id"])
    assert await _faculty_of(S["OFF_B"]) == {U["f1"], U["f2"]}


async def t_email_goes_only_to_the_faculty_members_own_hod_and_an_audit_entry_is_written():
    mails = await _emails()
    assert len(mails) == 1 and mails[0].recipient == f"{_PFX}hod2_{_TAG}@avfu.ac.in", [m.recipient for m in mails]
    assert not await _emails("hod1"), "the offering department's HOD is not notified (they did the assigning)"
    body = mails[0].body
    assert "ZZTEST" in body and f"ZZOOD-{_TAG}" in body and "no action is needed" in body
    async with AsyncSessionLocal() as db:
        n = (await db.execute(select(func.count()).select_from(AuditLog).where(AuditLog.action == "offering.faculty.other_department", AuditLog.entity_id == str(S["OFF_B"])))).scalar_one()
    assert n == 1


async def t_existing_outside_faculty_stay_valid_without_the_flag_and_new_ones_need_it():
    before = len(await _emails())
    r = await _call("PATCH", f"/courses/offerings/{S['OFF_B']}", TOK["hod1"], json={"faculty_ids": [str(U["f1"]), str(U["f2"])], "leader_id": str(U["f1"]), "max_enrollment": 55})
    assert r.status_code == 200, r.text                                    # unchanged list, flag off: fine, and no second email
    assert len(await _emails()) == before
    r = await _call("PATCH", f"/courses/offerings/{S['OFF_B']}", TOK["hod1"], json={"faculty_ids": [str(U["f1"]), str(U["f2"]), str(U["f2b"])], "leader_id": str(U["f1"])})
    assert r.status_code == 403, r.text                                    # a NEW outside member without the flag
    r = await _call("PATCH", f"/courses/offerings/{S['OFF_B']}", TOK["hod1"],
                    json={"faculty_ids": [str(U["f1"]), str(U["f2"]), str(U["f2b"])], "leader_id": str(U["f1"]), "allow_other_departments": True})
    assert r.status_code == 200, r.text
    assert len(await _emails()) == before + 1, "one more email, only for the newly added person"
    assert await _faculty_of(S["OFF_B"]) == {U["f1"], U["f2"], U["f2b"]}


async def t_adding_one_faculty_member_follows_the_same_rule():
    base = f"/courses/offerings/{S['OFF_A']}/faculty"
    r = await _call("POST", base, TOK["hod1"], params={"faculty_id": str(U["f2"])})
    assert r.status_code == 403, r.text
    before = len(await _emails())
    r = await _call("POST", base, TOK["hod1"], params={"faculty_id": str(U["f2"]), "allow_other_departments": "true"})
    assert r.status_code == 200, r.text
    assert len(await _emails()) == before + 1 and U["f2"] in await _faculty_of(S["OFF_A"])
    r = await _call("POST", base, TOK["hod2"], params={"faculty_id": str(U["f2b"]), "allow_other_departments": "true"})
    assert r.status_code == 403, r.text                                    # the other department's HOD cannot manage this offering at all


async def t_faculty_search_endpoint():
    r = await _call("GET", "/courses/offerings/faculty-candidates", TOK["hod1"], params={"search": f"OODF2B{_TAG}"})
    assert r.status_code == 200, r.text
    rows = r.json()
    assert len(rows) == 1 and set(rows[0]) == {"id", "full_name", "departments"} and rows[0]["id"] == str(U["f2b"]) and rows[0]["departments"] == [S["D2"].name], rows
    assert (await _call("GET", "/courses/offerings/faculty-candidates", TOK["hod1"], params={"search": "Z"})).json() == [], "under 2 characters: nothing"
    assert (await _call("GET", "/courses/offerings/faculty-candidates", TOK["hod1"], params={"search": "%%"})).json() == [], "wildcards are not passed through"
    names = {x["id"] for x in (await _call("GET", "/courses/offerings/faculty-candidates", TOK["sa"], params={"search": f"OOD"})).json()}
    assert str(U["f2"]) in names and str(U["f1"]) in names, "faculty of every department"
    assert str(U["f2off"]) not in names and str(U["hodnf"]) not in names, "inactive users and non-faculty are never listed"
    assert (await _call("GET", "/courses/offerings/faculty-candidates", TOK["f1"], params={"search": "OOD"})).status_code == 403, "faculty cannot browse the list"
    assert (await _call("GET", "/courses/offerings/faculty-candidates", None, params={"search": "OOD"})).status_code in (401, 403)


async def t_grading_access_follows_the_offering_not_the_faculty_members_department():
    async with AsyncSessionLocal() as db:
        assert await grading._is_offering_instructor(db, S["OFF_B"], U["f2"]), "the outside instructor reaches the gradesheet through the offering's faculty row"
        assert not await grading._is_offering_instructor(db, S["OFF_B"], U["f1b"]), "an unassigned colleague does not"
        off = await db.get(CourseOffering, S["OFF_B"])
    hod_offering = SimpleNamespace(active_department_id=S["D1"].id)
    hod_home = SimpleNamespace(active_department_id=S["D2"].id)
    assert grading._dept_matches(hod_offering, off) and not grading._dept_matches(hod_home, off), "the OFFERING's HOD approves; the faculty member's home HOD does not"


async def main():
    try:
        await _setup()
        for name, fn in {
            "FLAG OFF: another department's faculty refused, own department unchanged, no email": t_flag_off_keeps_the_department_rule,
            "FLAG ON: only ACTIVE faculty of some department (inactive and non-faculty refused)": t_flag_on_allows_only_active_faculty_of_some_department,
            "EMAIL: only to the faculty member's own HOD, once; audit entry written": t_email_goes_only_to_the_faculty_members_own_hod_and_an_audit_entry_is_written,
            "EDIT: existing outside faculty stay valid without the flag; a new one needs it and gets one email": t_existing_outside_faculty_stay_valid_without_the_flag_and_new_ones_need_it,
            "ADD ONE: same rule through POST /offerings/{id}/faculty": t_adding_one_faculty_member_follows_the_same_rule,
            "SEARCH: GET /courses/offerings/faculty-candidates (roles, 2+ characters, fields, no inactive/non-faculty)": t_faculty_search_endpoint,
            "GRADING: instructor via the offering row; the offering's HOD (not the home HOD) approves": t_grading_access_follows_the_offering_not_the_faculty_members_department,
        }.items():
            try:
                await fn()
                record(name, True)
            except Exception as e:  # noqa: BLE001
                import traceback
                record(name, False, f"{type(e).__name__}: {e} @ {traceback.extract_tb(e.__traceback__)[-1].lineno}")
    finally:
        await _teardown()
        async with AsyncSessionLocal() as db:
            left = (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"{_PFX}%")))).scalar_one()
        record("cleanup: no ZZTEST rows remain", left == 0, str(left))
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    sys.exit(1 if FAILED else 0)


if __name__ == "__main__":
    asyncio.run(main())
