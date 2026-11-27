"""Standalone HTTP-level tests for faculty deletion requests and Super Admin deactivate/delete (BUSINESS_LOGIC.md AO).

Everything created is `zztest_fdel_...` and removed in `finally`.

    cd backend && .venv/bin/python -m tests.run_on_disposable tests.test_faculty_deletion
"""
import asyncio
import hashlib
import sys
import uuid

import httpx
from sqlalchemy import delete, func, or_, select

from app.core.security import create_access_token
from app.db.base import AsyncSessionLocal
from app.main import app
from app.models.audit import AuditLog, Notification
from app.models.faculty_deletion import FacultyDeletionRequest
from app.models.research import AdvisoryCommittee, CommitteeMember
from app.models.user import College, Department, RefreshToken, User, UserRole, UserRoleAssignment

_TAG = uuid.uuid4().hex[:6]
_PFX = "zztest_fdel_"
PASSED: list[str] = []
FAILED: list[tuple[str, str]] = []
U: dict[str, uuid.UUID] = {}
TOK: dict[str, str] = {}
S: dict = {}


def record(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name if ok else (name, detail))
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


async def _call(method, url, token, **kw) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120) as c:
        return await c.request(method, f"/api/v1{url}", headers=headers, **kw)


async def _mk(key, role, dept=None, college=None, extra_roles=()):
    async with AsyncSessionLocal() as db:
        u = User(email=f"{_PFX}{key}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name=f"FDEL{key.upper()}", role=role,
                 department_id=dept.id if dept else None, college_id=college.id if college else None,
                 is_active=True, is_verified=True, gender="Male")
        db.add(u)
        await db.flush()
        U[key] = u.id
        first = None
        for r, d in ((role, dept), *extra_roles):
            if r == UserRole.STUDENT:
                continue
            a = UserRoleAssignment(user_id=u.id, role=r, department_id=d.id if d and r in (UserRole.HOD, UserRole.FACULTY) else None)
            db.add(a)
            await db.flush()
            first = first or a.id
        rt = uuid.uuid4()
        db.add(RefreshToken(id=rt, user_id=u.id, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(),
                            device_info="ZZTEST-fdel", active_role_assignment_id=first))
        await db.commit()
    TOK[key] = create_access_token(str(U[key]), {"sid": str(rt)})


async def _user(key):
    async with AsyncSessionLocal() as db:
        return await db.get(User, U[key])


async def _setup():
    async with AsyncSessionLocal() as db:
        d1, d2 = (await db.execute(select(Department).order_by(Department.code).limit(2))).scalars().all()
        col = College(name=f"ZZTEST FDEL College {_TAG}", code=f"ZZFD{_TAG.upper()}"[:20])
        db.add(col)
        await db.commit()
    S["D1"], S["D2"], S["COL"] = d1, d2, col
    F, H = UserRole.FACULTY, UserRole.HOD
    await _mk("sa", UserRole.SUPER_ADMIN)
    await _mk("hod1", H, d1)
    await _mk("hod2", H, d2)
    await _mk("f_busy", F, d1)
    await _mk("f_records", F, d1)
    await _mk("f_clean", F, d1, col)
    await _mk("f_reject", F, d1)
    await _mk("f_other", F, d2)
    await _mk("stu", UserRole.STUDENT, d1)
    async with AsyncSessionLocal() as db:
        c = AdvisoryCommittee(student_id=U["stu"], research_title="ZZTEST fdel", status="hod_approved")
        db.add(c)
        await db.flush()
        db.add(CommitteeMember(committee_id=c.id, faculty_id=U["f_busy"], role="major_advisor", accepted=True))
        # a historical record authored by f_records (it did something in AMS)
        db.add(AuditLog(user_id=U["f_records"], action="zztest.fdel", entity_type="zztest", entity_id="x"))
        await db.commit()


async def _teardown():
    async with AsyncSessionLocal() as db:
        ids = list(U.values())
        await db.execute(delete(FacultyDeletionRequest).where(or_(FacultyDeletionRequest.faculty_email_snapshot.like(f"{_PFX}%"))))
        await db.execute(delete(AuditLog).where(or_(AuditLog.user_id.in_(ids), AuditLog.entity_id.in_([str(i) for i in ids]))))
        await db.execute(delete(AdvisoryCommittee).where(AdvisoryCommittee.research_title == "ZZTEST fdel"))
        await db.execute(delete(Notification).where(Notification.user_id.in_(ids)))
        await db.execute(delete(RefreshToken).where(RefreshToken.user_id.in_(ids)))
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(ids)))
        await db.execute(delete(User).where(User.email.like(f"{_PFX}%")))
        await db.execute(delete(College).where(College.name.like("ZZTEST FDEL College%")))
        await db.commit()


async def _request(faculty_key, tok="hod1", reason="ZZTEST no longer with the department", expect=201):
    r = await _call("POST", "/faculty-deletion-requests", TOK[tok], json={"faculty_id": str(U[faculty_key]), "reason": reason})
    assert r.status_code == expect, (r.status_code, r.text)
    return r.json().get("id")


async def t_hod_request_rules():
    assert (await _call("POST", "/faculty-deletion-requests", TOK["hod1"], json={"faculty_id": str(U["f_clean"]), "reason": "  "})).status_code == 400
    await _request("f_other", expect=404)                       # other department's faculty
    await _request("hod1", expect=400)                           # self
    await _request("f_clean", tok="f_busy", expect=403)          # faculty cannot request
    await _request("f_clean", tok="sa", expect=403)              # requests are an HOD action
    assert (await _call("POST", "/faculty-deletion-requests", TOK["hod1"], json={"faculty_id": str(U["f_clean"]), "reason": "r", "status": "approved"})).status_code == 422
    rid = await _request("f_clean")
    await _request("f_clean", expect=409)                        # one pending per faculty
    async with AsyncSessionLocal() as db:
        n = (await db.execute(select(func.count()).select_from(Notification).where(
            Notification.user_id == U["sa"], Notification.entity_id == rid))).scalar_one()
    assert n == 1, "every active Super Admin is notified in-app"
    # HOD sees own department only; the other HOD sees nothing; Super Admin sees it
    assert [x["id"] for x in (await _call("GET", "/faculty-deletion-requests", TOK["hod1"])).json()] == [rid]
    assert (await _call("GET", "/faculty-deletion-requests", TOK["hod2"])).json() == []
    assert rid in [x["id"] for x in (await _call("GET", "/faculty-deletion-requests", TOK["sa"], params={"status": "pending"})).json()]
    # cancel: other HOD 404, own HOD ok, then a fresh request is allowed
    assert (await _call("POST", f"/faculty-deletion-requests/{rid}/cancel", TOK["hod2"])).status_code == 404
    assert (await _call("POST", f"/faculty-deletion-requests/{rid}/cancel", TOK["hod1"])).status_code == 200
    assert (await _call("POST", f"/faculty-deletion-requests/{rid}/cancel", TOK["hod1"])).status_code == 400
    S["clean_rid"] = await _request("f_clean")


async def t_impact_alerts():
    imp = (await _call("GET", f"/auth/users/{U['f_busy']}/removal-impact", TOK["sa"])).json()
    assert imp["blocking"] and imp["blocking"][0]["label"].startswith("Advisory Committee") and "ZZTEST FDELSTU" in imp["blocking"][0]["details"], imp
    assert imp["can_deactivate"] is False and imp["can_delete"] is False
    imp = (await _call("GET", f"/auth/users/{U['f_records']}/removal-impact", TOK["sa"])).json()
    assert not imp["blocking"] and imp["total_records"] >= 1 and imp["can_deactivate"] is True and imp["can_delete"] is False, imp
    assert any(r["table"] == "ams_audit_logs" for r in imp["records"])
    imp = (await _call("GET", f"/auth/users/{U['f_clean']}/removal-impact", TOK["sa"])).json()
    assert imp["can_delete"] is True and imp["records"] == [] and imp["roles"][0]["role"] == "faculty", imp
    assert (await _call("GET", f"/auth/users/{U['f_clean']}/removal-impact", TOK["hod1"])).status_code == 403


async def t_blocking_stops_both_actions():
    rid = await _request("f_busy")
    r = await _call("POST", f"/faculty-deletion-requests/{rid}/decide", TOK["sa"], json={"action": "deactivate"})
    assert r.status_code == 409 and "Advisory Committee" in r.json()["detail"], r.text
    assert (await _call("POST", f"/faculty-deletion-requests/{rid}/decide", TOK["sa"], json={"action": "delete"})).status_code == 409
    assert (await _call("PATCH", f"/auth/users/{U['f_busy']}", TOK["sa"], json={"is_active": False})).status_code == 409, "Users-page deactivate is guarded too"
    assert (await _call("DELETE", f"/auth/users/{U['f_busy']}", TOK["sa"])).status_code == 409
    assert (await _user("f_busy")).is_active is True
    # reject needs a remark
    assert (await _call("POST", f"/faculty-deletion-requests/{rid}/decide", TOK["sa"], json={"action": "reject"})).status_code == 400
    d = (await _call("POST", f"/faculty-deletion-requests/{rid}/decide", TOK["sa"], json={"action": "reject", "remark": "Reassign the advisee first"})).json()
    assert d["status"] == "rejected" and d["decision_remark"] == "Reassign the advisee first"
    assert (await _call("POST", f"/faculty-deletion-requests/{rid}/decide", TOK["sa"], json={"action": "reject", "remark": "x"})).status_code == 400, "decided once"


async def t_records_allow_deactivate_only():
    rid = await _request("f_records")
    r = await _call("POST", f"/faculty-deletion-requests/{rid}/decide", TOK["sa"], json={"action": "delete"})
    assert r.status_code == 409 and "records" in r.json()["detail"], r.text
    d = (await _call("POST", f"/faculty-deletion-requests/{rid}/decide", TOK["sa"], json={"action": "deactivate", "remark": "left"})).json()
    assert d["status"] == "approved" and d["decision"] == "deactivated"
    assert (await _user("f_records")).is_active is False
    async with AsyncSessionLocal() as db:
        msg = (await db.execute(select(Notification.message).where(Notification.user_id == U["hod1"], Notification.entity_id == rid))).scalar_one()
    assert "deactivated" in msg, "the HOD is notified of the outcome"
    # Show inactive (Super Admin only) + reactivate
    base = {x["id"] for x in (await _call("GET", "/auth/users", TOK["sa"])).json()}
    with_inactive = {x["id"] for x in (await _call("GET", "/auth/users", TOK["sa"], params={"include_inactive": "true"})).json()}
    assert str(U["f_records"]) not in base and str(U["f_records"]) in with_inactive
    hod_view = {x["id"] for x in (await _call("GET", "/auth/users", TOK["hod1"], params={"include_inactive": "true"})).json()}
    assert str(U["f_records"]) not in hod_view, "include_inactive is ignored for non-Super Admins"
    assert (await _call("PATCH", f"/auth/users/{U['f_records']}", TOK["sa"], json={"is_active": True})).status_code == 200
    assert (await _user("f_records")).is_active is True


async def t_clean_account_hard_delete():
    rid = S["clean_rid"]
    d = (await _call("POST", f"/faculty-deletion-requests/{rid}/decide", TOK["sa"], json={"action": "delete"})).json()
    assert d["status"] == "approved" and d["decision"] == "deleted" and d["faculty_id"] is None and d["faculty_name"] == "ZZTEST FDELF_CLEAN", d
    async with AsyncSessionLocal() as db:
        assert await db.get(User, U["f_clean"]) is None
        assert (await db.execute(select(func.count()).select_from(UserRoleAssignment).where(UserRoleAssignment.user_id == U["f_clean"]))).scalar_one() == 0
        log = (await db.execute(select(AuditLog).where(AuditLog.action == "user.delete", AuditLog.entity_id == str(U["f_clean"])))).scalar_one()
    assert log.user_id == U["sa"] and log.old_value["email"].startswith(_PFX)


async def t_direct_delete_and_filters():
    await _mk("f_direct", UserRole.FACULTY, S["D2"], S["COL"])
    # College filter (and Department filter works by role assignment)
    rows = (await _call("GET", "/auth/users", TOK["sa"], params={"college_id": str(S["COL"].id)})).json()
    assert [x["id"] for x in rows] == [str(U["f_direct"])], rows
    rows = (await _call("GET", "/auth/users", TOK["sa"], params={"role": "faculty", "department_id": str(S["D2"].id)})).json()
    assert str(U["f_direct"]) in [x["id"] for x in rows] and str(U["f_busy"]) not in [x["id"] for x in rows]
    assert (await _call("DELETE", f"/auth/users/{U['f_direct']}", TOK["hod2"])).status_code == 403
    assert (await _call("DELETE", f"/auth/users/{U['sa']}", TOK["sa"])).status_code == 400, "never yourself"
    assert (await _call("DELETE", f"/auth/users/{U['stu']}", TOK["sa"])).status_code == 400, "students are managed under Students"
    assert (await _call("DELETE", f"/auth/users/{uuid.uuid4()}", TOK["sa"])).status_code == 404
    assert (await _call("DELETE", f"/auth/users/{U['f_direct']}", TOK["sa"])).status_code == 200
    assert (await _call("GET", f"/auth/users/{U['f_direct']}/removal-impact", TOK["sa"])).status_code == 404


async def main():
    try:
        await _setup()
        for name, fn in {
            "HOD REQUEST: reason required, own department only, not self, HOD-only, one pending, SA notified, cancel": t_hod_request_rules,
            "IMPACT: blocking work vs records vs clean account; Super Admin only": t_impact_alerts,
            "BLOCKING: current work stops deactivate AND delete (request and Users page); reject needs a remark": t_blocking_stops_both_actions,
            "RECORDS: delete refused, deactivate allowed, HOD notified; Show inactive + reactivate": t_records_allow_deactivate_only,
            "CLEAN: hard delete removes the account and its roles, keeps the request snapshot, audited": t_clean_account_hard_delete,
            "DIRECT: Super Admin delete guards (self, student, non-SA, missing); College/Department filters": t_direct_delete_and_filters,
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
        record("cleanup: no ZZTEST faculty-deletion rows remain", left == 0, str(left))
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    sys.exit(1 if FAILED else 0)


if __name__ == "__main__":
    asyncio.run(main())
