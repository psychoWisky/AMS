"""Course Registration: card signatures per level (BUSINESS_LOGIC.md AV.1) and Request Tracker visibility (AV.2).

    cd backend && .venv/bin/python -m tests.run_on_disposable tests.test_registration_signatures
"""
import asyncio
import hashlib
import sys
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import delete, func, select

from app.api.v1.endpoints.enrollment import _card_signatures
from app.core.security import create_access_token
from app.db.base import AsyncSessionLocal
from app.main import app
from app.models.academic import Semester
from app.models.enrollment import CourseRegistration
from app.models.request_tracking import RequestEvent
from app.models.user import Department, RefreshToken, User, UserRole, UserRoleAssignment

_TAG = uuid.uuid4().hex[:6]
_DEVICE = "ZZTEST-regsig"
U: dict = {}
TOK: dict = {}
S: dict = {}
PASSED: list = []
FAILED: list = []


def record(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name if ok else (name, detail))
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


async def _mk_user(key, role, dept):
    async with AsyncSessionLocal() as db:
        u = User(email=f"zztest_rs_{key}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name=f"RS{key.upper()}", role=role,
                 department_id=dept.id if dept else None, student_roll=f"ZZRS-{key}-{_TAG}" if role == UserRole.STUDENT else None,
                 mobile="9876543210", gender="Male", is_active=True, is_verified=True)
        db.add(u)
        await db.flush()
        U[key] = u.id
        if role != UserRole.STUDENT:
            db.add(UserRoleAssignment(user_id=u.id, role=role, department_id=dept.id if dept else None))
        rt = uuid.uuid4()
        db.add(RefreshToken(id=rt, user_id=u.id, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(), device_info=_DEVICE))
        await db.commit()
    TOK[key] = create_access_token(str(U[key]), {"sid": str(rt)})


async def _setup():
    async with AsyncSessionLocal() as db:
        d1, d2 = (await db.execute(select(Department).where(Department.code != "LPM").order_by(Department.code).limit(2))).scalars().all()
        S["sem"] = (await db.execute(select(Semester).limit(1))).scalar_one()
    for key, role, dept in (("stu", UserRole.STUDENT, d1), ("old", UserRole.STUDENT, d1), ("ma", UserRole.FACULTY, d1), ("hod", UserRole.HOD, d1),
                            ("hod2", UserRole.HOD, d2), ("ic", UserRole.FACULTY, d1), ("dpgs", UserRole.FACULTY, None)):
        await _mk_user(key, role, dept)
    async with AsyncSessionLocal() as db:
        for key, stage in (("stu", "dpgs_approved"), ("old", "incharge_pending")):
            r = CourseRegistration(student_id=U[key], semester_id=S["sem"].id, calendar_id=S["sem"].calendar_id, stage=stage,
                                   card_submitted_at=datetime.now(timezone.utc) - timedelta(days=5) + timedelta(hours=10))
            db.add(r)
            await db.flush()
            S[key] = r.id
        t0 = datetime.now(timezone.utc) - timedelta(days=5)
        ev = lambda h, action, actor, label: RequestEvent(module="course_registration", request_id=str(S["stu"]), action=action,  # noqa: E731
                                                          stage_label=label, actor_id=U[actor], created_at=t0 + timedelta(hours=h))
        db.add_all([
            ev(0, "submitted", "stu", "Registration Card submitted by student"),
            ev(1, "approved", "ma", "Major Advisor"), ev(2, "reverted", "hod", "HOD"),          # cycle 1: reverted at HOD
            ev(10, "submitted", "stu", "Registration Card submitted by student"),
            ev(11, "approved", "ma", "Major Advisor"), ev(12, "approved", "hod", "HOD"),        # cycle 2: fully approved
            ev(13, "approved", "ic", "Incharge Academic Cell"), ev(14, "approved", "dpgs", "DPGS"),
        ])
        await db.commit()


async def _teardown():
    async with AsyncSessionLocal() as db:
        uids = select(User.id).where(User.email.like(f"%{_TAG}@%"))
        await db.execute(delete(RequestEvent).where(RequestEvent.request_id.in_([str(S.get("stu")), str(S.get("old"))])))
        await db.execute(delete(CourseRegistration).where(CourseRegistration.student_id.in_(uids)))
        await db.execute(delete(RefreshToken).where(RefreshToken.device_info == _DEVICE))
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(uids)))
        await db.execute(delete(User).where(User.email.like(f"%{_TAG}@%")))
        await db.commit()


async def t_signatures_current_cycle():
    async with AsyncSessionLocal() as db:
        sigs = await _card_signatures(await db.get(CourseRegistration, S["stu"]), db)
        names = {u.id: u.full_name for u in (await db.execute(select(User).where(User.email.like(f"%{_TAG}@%")))).scalars().all()}
    assert [s["level"] for s in sigs] == ["Student", "Major Advisor", "HOD", "Incharge Academic Cell", "DPGS"]
    assert all(s["signed"] and s["signed_at"] and s["signed_at"].endswith("IST") for s in sigs), sigs
    assert [s["name"] for s in sigs] == [names[U[k]] for k in ("stu", "ma", "hod", "ic", "dpgs")], "the student + the actual approvers"
    assert [s["action"] for s in sigs] == ["Submitted"] + ["Approved"] * 4
    ma_cycle2 = sigs[1]["signed_at"]
    from zoneinfo import ZoneInfo
    t11 = (datetime.now(timezone.utc) - timedelta(days=5) + timedelta(hours=11)).astimezone(ZoneInfo("Asia/Kolkata"))
    assert t11.strftime("%d-%b-%Y") in ma_cycle2, ("the cycle-2 MA approval, not cycle 1", ma_cycle2)


async def t_partial_and_prelog():
    async with AsyncSessionLocal() as db:
        sigs = await _card_signatures(await db.get(CourseRegistration, S["old"]), db)
    assert [s["signed"] for s in sigs] == [True, True, True, False, False], ("pre-log registration at incharge_pending", sigs)
    assert sigs[1]["signed_at"] is None and sigs[4]["name"] is None, "no stored approval time before the approval log existed"


async def t_tracker_visibility():
    async def ids(who):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120) as c:
            r = await c.get("/api/v1/requests", params={"tab": "history", "module": "course_registration"}, headers={"Authorization": f"Bearer {TOK[who]}"})
        assert r.status_code == 200, r.text
        return {x["id"] for x in r.json()} & {str(S["stu"]), str(S["old"])}
    assert await ids("hod") == {str(S["stu"]), str(S["old"])}, "HOD sees the whole department"
    assert await ids("hod2") == set(), "another department's HOD does not"
    async with AsyncSessionLocal() as db:   # promote the DPGS user's active role
        await db.execute(UserRoleAssignment.__table__.update().where(UserRoleAssignment.user_id == U["dpgs"]).values(role=UserRole.DPGS))
        await db.commit()
    assert await ids("dpgs") == {str(S["stu"]), str(S["old"])}, "DPGS sees all"


async def main():
    await _setup()
    try:
        for name, fn in {
            "SIGNATURES: all four levels, actual approvers, IST time, current cycle after a revert": t_signatures_current_cycle,
            "SIGNATURES: partial chain and pre-log fallback (names, no date)": t_partial_and_prelog,
            "TRACKER: HOD sees department registrations, other HOD not, DPGS all": t_tracker_visibility,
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
