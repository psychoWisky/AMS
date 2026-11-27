"""Standalone HTTP-level tests: HOD adds faculty from another College/Outstation (Super Admin approves), removes them
again, Switch Role shows the College, home-department-only edit, designation display order (BUSINESS_LOGIC.md AP).

    cd backend && .venv/bin/python -m tests.run_on_disposable tests.test_faculty_membership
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
from app.models.audit import Notification
from app.models.faculty_membership import FacultyMembershipRequest
from app.models.research import AdvisoryCommittee, CommitteeMember
from app.models.user import College, Department, DepartmentCollege, Designation, RefreshToken, User, UserRole, UserRoleAssignment

_TAG = uuid.uuid4().hex[:6]
_PFX = "zztest_fmem_"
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


async def _mk(key, role, dept=None, designation=None):
    async with AsyncSessionLocal() as db:
        u = User(email=f"{_PFX}{key}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name=f"FMEM{key.upper()}", role=role,
                 department_id=dept.id if dept else None, designation=designation, is_active=True, is_verified=True)
        db.add(u)
        await db.flush()
        U[key] = u.id
        a = None
        if role != UserRole.STUDENT:
            a = UserRoleAssignment(user_id=u.id, role=role, department_id=dept.id if dept and role in (UserRole.HOD, UserRole.FACULTY) else None)
            db.add(a)
            await db.flush()
        rt = uuid.uuid4()
        db.add(RefreshToken(id=rt, user_id=u.id, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(),
                            device_info="ZZTEST-fmem", active_role_assignment_id=a.id if a else None))
        await db.commit()
    TOK[key] = create_access_token(str(U[key]), {"sid": str(rt)})


async def _setup():
    async with AsyncSessionLocal() as db:
        c1 = College(name=f"ZZTEST FMEM College One {_TAG}", code=f"ZZF1{_TAG}"[:20])
        c2 = College(name=f"ZZTEST FMEM Outstation Two {_TAG}", code=f"ZZF2{_TAG}"[:20])
        depts = {k: Department(name=f"ZZTEST FMEM {k} {_TAG}", code=f"ZZ{k}{_TAG}"[:20], stream="veterinary") for k in ("D1", "D2", "D3", "DX")}
        db.add_all([c1, c2, *depts.values()])
        await db.flush()
        db.add_all([DepartmentCollege(department_id=depts["D1"].id, college_id=c1.id),
                    DepartmentCollege(department_id=depts["D2"].id, college_id=c2.id),
                    DepartmentCollege(department_id=depts["D3"].id, college_id=c1.id)])   # DX: unmapped
        await db.commit()
    S.update(C1=c1, C2=c2, **depts)
    F, H = UserRole.FACULTY, UserRole.HOD
    await _mk("sa", UserRole.SUPER_ADMIN)
    await _mk("hod1", H, depts["D1"])
    await _mk("hod2", H, depts["D2"])
    await _mk("hodx", H, depts["DX"])
    await _mk("f1", F, depts["D1"], "Assistant Professor")
    await _mk("f2", F, depts["D2"], "Professor")
    await _mk("f3", F, depts["D3"], "Associate Professor")
    await _mk("fx", F, depts["DX"])
    await _mk("stu", UserRole.STUDENT, depts["D1"])


async def _teardown():
    async with AsyncSessionLocal() as db:
        ids = list(U.values())
        await db.execute(delete(FacultyMembershipRequest).where(FacultyMembershipRequest.faculty_id.in_(ids)))
        await db.execute(delete(AdvisoryCommittee).where(AdvisoryCommittee.research_title == "ZZTEST fmem"))
        await db.execute(delete(Notification).where(Notification.user_id.in_(ids)))
        await db.execute(delete(RefreshToken).where(RefreshToken.user_id.in_(ids)))
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(ids)))
        await db.execute(delete(User).where(User.email.like(f"{_PFX}%")))
        await db.execute(delete(Department).where(Department.name.like("ZZTEST FMEM%")))
        await db.execute(delete(College).where(College.name.like("ZZTEST FMEM%")))
        await db.commit()


async def _faculty_ids_in(hod_key):
    return [x["id"] for x in (await _call("GET", "/auth/users", TOK[hod_key], params={"role": "faculty"})).json()]


async def t_candidates():
    rows = (await _call("GET", "/faculty-membership/candidates", TOK["hod1"])).json()
    ids = {r["id"] for r in rows}
    assert str(U["f2"]) in ids, rows
    for k in ("f1", "f3", "fx", "hod1"):
        assert str(U[k]) not in ids, f"{k} must not be a candidate (own dept / same college / unknown college / self)"
    f2 = next(r for r in rows if r["id"] == str(U["f2"]))
    assert f2["college_name"] == S["C2"].name and f2["department_name"] == S["D2"].name
    assert [r["id"] for r in (await _call("GET", "/faculty-membership/candidates", TOK["hod1"], params={"college_id": str(S["C2"].id)})).json()] == [str(U["f2"])]
    assert (await _call("GET", "/faculty-membership/candidates", TOK["hod1"], params={"college_id": str(S["C1"].id)})).json() == []
    assert (await _call("GET", "/faculty-membership/candidates", TOK["hod1"], params={"department_id": str(S["D3"].id)})).json() == []
    assert [r["id"] for r in (await _call("GET", "/faculty-membership/candidates", TOK["hod1"], params={"q": "FMEMF2"})).json()] == [str(U["f2"])]
    r = await _call("GET", "/faculty-membership/candidates", TOK["hodx"])
    assert r.status_code == 400 and "not mapped" in r.json()["detail"], "an unmapped HOD department cannot decide 'different college'"
    assert (await _call("GET", "/faculty-membership/candidates", TOK["f1"])).status_code == 403


async def t_add_request_and_approval():
    req = lambda key, remark="ZZTEST needed for PG teaching", tok="hod1", kind="add": _call(
        "POST", "/faculty-membership/requests", TOK[tok], json={"kind": kind, "faculty_id": str(U[key]), "remark": remark})
    assert (await req("f2", remark="  ")).status_code == 400
    assert (await req("f3")).status_code == 400, "same College/Outstation is refused"
    assert (await req("f1")).status_code == 409, "already in the department"
    assert (await req("f2", tok="f1")).status_code == 403
    r = await req("f2")
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    assert (await req("f2")).status_code == 409, "one pending request per faculty/department"
    assert next(x for x in (await _call("GET", "/faculty-membership/candidates", TOK["hod1"])).json() if x["id"] == str(U["f2"]))["request_pending"] is True
    async with AsyncSessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(Notification).where(Notification.user_id == U["sa"], Notification.entity_id == rid))).scalar_one() == 1
    assert [x["id"] for x in (await _call("GET", "/faculty-membership/requests", TOK["hod2"])).json()] == [], "other HODs do not see it"
    assert (await _call("POST", f"/faculty-membership/requests/{rid}/decide", TOK["hod1"], json={"action": "approve"})).status_code == 403
    assert (await _call("POST", f"/faculty-membership/requests/{rid}/decide", TOK["sa"], json={"action": "reject"})).status_code == 400
    d = (await _call("POST", f"/faculty-membership/requests/{rid}/decide", TOK["sa"], json={"action": "approve", "remark": "ok"})).json()
    assert d["status"] == "approved", d
    assert str(U["f2"]) in await _faculty_ids_in("hod1"), "now in hod1's faculty list"
    me = (await _call("GET", "/auth/me", TOK["f2"])).json()
    labels = {(a["department_name"], a["college_name"]) for a in me["assigned_role_assignments"]}
    assert (S["D1"].name, S["C1"].name) in labels and (S["D2"].name, S["C2"].name) in labels, labels
    async with AsyncSessionLocal() as db:
        msgs = (await db.execute(select(Notification.message).where(Notification.entity_id == rid, Notification.user_id.in_([U["f2"], U["hod1"]])))).scalars().all()
    assert len(msgs) == 2 and any("Switch Role" in m for m in msgs)
    # home college shown in the Users directory
    row = next(x for x in (await _call("GET", "/auth/users", TOK["sa"])).json() if x["id"] == str(U["f2"]))
    assert row["home_college_name"] == S["C2"].name


async def t_edit_home_department_only():
    assert (await _call("PATCH", f"/auth/faculty/{U['f2']}", TOK["hod1"], json={"mobile": "9000000001"})).status_code == 403
    assert (await _call("PATCH", f"/auth/faculty/{U['f2']}", TOK["hod2"], json={"mobile": "9000000002"})).status_code == 200
    assert (await _call("PATCH", f"/auth/faculty/{U['f1']}", TOK["hod1"], json={"mobile": "9000000003"})).status_code == 200


async def t_remove_request():
    req = lambda key: _call("POST", "/faculty-membership/requests", TOK["hod1"], json={"kind": "remove", "faculty_id": str(U[key]), "remark": "ZZTEST no longer needed"})
    assert (await req("f1")).status_code == 400, "own home faculty use the account removal request instead"
    assert (await req("f3")).status_code == 404, "not in the department"
    rid = (await req("f2")).json()["id"]
    assert (await _call("POST", f"/faculty-membership/requests/{rid}/cancel", TOK["hod2"])).status_code == 404
    assert (await _call("POST", f"/faculty-membership/requests/{rid}/cancel", TOK["hod1"])).status_code == 200
    rid = (await req("f2")).json()["id"]
    async with AsyncSessionLocal() as db:   # f2 sits on a D1 student's committee -> current work in D1
        c = AdvisoryCommittee(student_id=U["stu"], research_title="ZZTEST fmem", status="hod_approved")
        db.add(c)
        await db.flush()
        db.add(CommitteeMember(committee_id=c.id, faculty_id=U["f2"], role="member_minor", accepted=True))
        await db.commit()
    r = await _call("POST", f"/faculty-membership/requests/{rid}/decide", TOK["sa"], json={"action": "approve"})
    assert r.status_code == 409 and "Advisory Committee" in r.json()["detail"], r.text
    async with AsyncSessionLocal() as db:
        await db.execute(delete(AdvisoryCommittee).where(AdvisoryCommittee.research_title == "ZZTEST fmem"))
        await db.commit()
    assert (await _call("POST", f"/faculty-membership/requests/{rid}/decide", TOK["sa"], json={"action": "approve"})).json()["status"] == "approved"
    assert str(U["f2"]) not in await _faculty_ids_in("hod1")
    assert str(U["f2"]) in await _faculty_ids_in("hod2"), "home department untouched"


async def t_designation_order():
    rows = (await _call("GET", "/admin/designations", TOK["hod1"])).json()
    orders = {r["name"]: r["sort_order"] for r in rows}
    assert orders.get("Professor") == 1 and orders.get("Associate Professor") == 2 and orders.get("Assistant Professor") == 3, orders
    names = [r["name"] for r in rows]
    assert names.index("Professor") < names.index("Associate Professor") < names.index("Assistant Professor")
    async with AsyncSessionLocal() as db:
        pid = (await db.execute(select(Designation.id).where(Designation.name == "Professor"))).scalar_one()
    assert (await _call("PATCH", f"/admin/designations/{pid}", TOK["sa"], json={"sort_order": 9})).status_code == 200
    assert next(r for r in (await _call("GET", "/admin/designations", TOK["sa"])).json() if r["name"] == "Professor")["sort_order"] == 9
    assert (await _call("PATCH", f"/admin/designations/{pid}", TOK["sa"], json={"sort_order": 1})).status_code == 200


async def main():
    try:
        await _setup()
        for name, fn in {
            "CANDIDATES: other College/Outstation only (own dept, same college, unknown college, self excluded); college/department/search filters; unmapped HOD dept refused": t_candidates,
            "ADD: remark required, same-college refused, one pending, SA notified; approve -> FACULTY role in the HOD's dept, Switch Role shows the College, HOD + faculty notified": t_add_request_and_approval,
            "EDIT: only the HOD of the faculty member's home department can edit": t_edit_home_department_only,
            "REMOVE: only for added faculty, cancel, blocked by current work in that department, then the role is removed (home dept untouched)": t_remove_request,
            "DESIGNATION ORDER: seeded 1/2/3, listed in order, Super Admin can change it": t_designation_order,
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
        record("cleanup: no ZZTEST faculty-membership rows remain", left == 0, str(left))
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    sys.exit(1 if FAILED else 0)


if __name__ == "__main__":
    asyncio.run(main())
