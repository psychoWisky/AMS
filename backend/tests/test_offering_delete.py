"""HTTP-level tests: DELETE /courses/offerings/{id} — only a CLOSED offering that no enrolment / gradesheet / result points to; teachers go with it; audited.

    cd backend && .venv/Scripts/python.exe -m tests.run_on_disposable tests.test_offering_delete
Reuses the synthetic fixtures of test_offering_other_department_faculty (ZZTEST rows, all removed in `finally`).
"""
import asyncio
import sys
import uuid

from sqlalchemy import delete, func, select

from app.db.base import AsyncSessionLocal
from app.models.audit import AuditLog
from app.models.course import CourseOffering, OfferingFaculty
from app.models.enrollment import StudentEnrollment
from app.models.grading import GradeSheet
from app.models.user import User, UserRole
from tests import test_offering_other_department_faculty as fx
from tests.test_offering_other_department_faculty import S, TOK, U, _body, _call, record


async def _offering(section, faculty=("f1",)) -> uuid.UUID:
    r = await _call("POST", "/courses/offerings", TOK["hod1"], json=_body(list(faculty), section=section))
    assert r.status_code == 201, r.text
    return uuid.UUID(r.json()["id"])


async def _exists(oid) -> bool:
    async with AsyncSessionLocal() as db:
        return await db.get(CourseOffering, oid) is not None


async def _close(oid):
    assert (await _call("PATCH", f"/courses/offerings/{oid}/status", TOK["hod1"], params={"status": "closed"})).status_code == 200


async def t_only_closed_and_only_own_department():
    o = await _offering("D1")
    assert (await _call("DELETE", f"/courses/offerings/{o}", TOK["hod1"])).status_code == 400, "a draft cannot be deleted"
    await _call("PATCH", f"/courses/offerings/{o}/status", TOK["hod1"], params={"status": "published"})
    assert (await _call("DELETE", f"/courses/offerings/{o}", TOK["hod1"])).status_code == 400, "a published one cannot either"
    await _close(o)
    assert (await _call("DELETE", f"/courses/offerings/{o}", TOK["hod2"])).status_code == 403, "another department's HOD"
    assert (await _call("DELETE", f"/courses/offerings/{o}", TOK["f1"])).status_code == 403, "faculty cannot delete"
    assert (await _call("DELETE", f"/courses/offerings/{uuid.uuid4()}", TOK["hod1"])).status_code == 404
    assert await _exists(o)
    S["CLOSED_OK"] = o


async def t_closed_clean_offering_is_deleted_with_its_teachers_and_audited():
    o = S["CLOSED_OK"]
    assert (await _call("DELETE", f"/courses/offerings/{o}", TOK["hod1"])).status_code == 204
    async with AsyncSessionLocal() as db:
        assert await db.get(CourseOffering, o) is None
        assert (await db.execute(select(func.count()).select_from(OfferingFaculty).where(OfferingFaculty.offering_id == o))).scalar_one() == 0
        n = (await db.execute(select(func.count()).select_from(AuditLog).where(AuditLog.action == "offering.delete", AuditLog.entity_id == str(o)))).scalar_one()
    assert n == 1, n


async def t_super_admin_may_delete_too():
    o = await _offering("D2")
    await _close(o)
    assert (await _call("DELETE", f"/courses/offerings/{o}", TOK["sa"])).status_code == 204 and not await _exists(o)


async def t_kept_when_enrolment_or_gradesheet_exists():
    async with AsyncSessionLocal() as db:
        stu = User(email=f"zztest_ood_stu_{fx._TAG}@avfu.ac.in", first_name="ZZTEST", last_name="STU", role=UserRole.STUDENT, is_active=True, is_verified=True)
        db.add(stu)
        await db.commit()
        U["stu"] = stu.id
    o1, o2 = await _offering("E1"), await _offering("G1")
    async with AsyncSessionLocal() as db:
        db.add(StudentEnrollment(student_id=U["stu"], offering_id=o1, status="approved"))
        db.add(GradeSheet(offering_id=o2, created_by=U["f1"]))
        await db.commit()
    for o, what in ((o1, "enrolments"), (o2, "gradesheets")):
        await _close(o)
        r = await _call("DELETE", f"/courses/offerings/{o}", TOK["hod1"])
        assert r.status_code == 409 and what in r.json()["detail"], r.text
        assert await _exists(o)
    S["KEEP"] = (o1, o2)


async def main():
    try:
        await fx._setup()
        for name, f in {
            "ONLY CLOSED: draft/published refused; other department, faculty 403; unknown 404": t_only_closed_and_only_own_department,
            "DELETE: closed clean offering removed with its teachers; one audit entry": t_closed_clean_offering_is_deleted_with_its_teachers_and_audited,
            "SUPER ADMIN may delete a closed offering": t_super_admin_may_delete_too,
            "KEPT: an enrolment or a gradesheet blocks deletion (409), offering stays": t_kept_when_enrolment_or_gradesheet_exists,
        }.items():
            try:
                await f()
                record(name, True)
            except Exception as e:  # noqa: BLE001
                import traceback
                record(name, False, f"{type(e).__name__}: {e} @ {traceback.extract_tb(e.__traceback__)[-1].lineno}")
    finally:
        async with AsyncSessionLocal() as db:
            offs = select(CourseOffering.id).where(CourseOffering.course_id == S.get("COURSE", uuid.uuid4()))
            await db.execute(delete(StudentEnrollment).where(StudentEnrollment.offering_id.in_(offs)))
            await db.execute(delete(GradeSheet).where(GradeSheet.offering_id.in_(offs)))
            await db.execute(delete(AuditLog).where(AuditLog.action == "offering.delete", AuditLog.new_value["deleted"].as_boolean() == True))  # noqa: E712
            await db.commit()
        await fx._teardown()
        async with AsyncSessionLocal() as db:
            left = (await db.execute(select(func.count()).select_from(User).where(User.email.like("zztest_ood_%")))).scalar_one()
        record("cleanup: no ZZTEST rows remain", left == 0, str(left))
    print(f"\n{len(fx.PASSED)} passed, {len(fx.FAILED)} failed")
    sys.exit(1 if fx.FAILED else 0)


if __name__ == "__main__":
    asyncio.run(main())
