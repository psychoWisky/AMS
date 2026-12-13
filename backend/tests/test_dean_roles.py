"""The three college Deans (migration 0088): Dean Veterinary / Dean Fishery / Associate Dean, each tied to ONE college chosen by the Super Admin; they see their college's students and
faculty (read-only) and may approve UG moderation only for a programme their college offers.

    cd backend && .venv/Scripts/python.exe -m tests.run_on_disposable tests.test_dean_roles
"""
import asyncio
import hashlib
import sys
import uuid
from types import SimpleNamespace

import httpx
from sqlalchemy import delete, func, select

from app.api.v1.endpoints.ug_moderation import _dean_covers, _deans
from app.core.config import settings
from app.core.security import create_access_token
from app.db.base import AsyncSessionLocal
from app.main import app
from app.models.user import College, CollegeProgram, Program, RefreshToken, User, UserRole, UserRoleAssignment

_TAG = uuid.uuid4().hex[:6]
U: dict = {}
TOK: dict = {}
S: dict = {}
PASSED: list = []
FAILED: list = []


def record(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name if ok else (name, detail))
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


async def _call(method, url, who, **kw) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120) as c:
        return await c.request(method, f"/api/v1{url}", headers={"Authorization": f"Bearer {TOK[who]}"}, **kw)


async def _mk(key, role, *, college=None, program=None, assign_college=None, roll=None):
    async with AsyncSessionLocal() as db:
        u = User(email=f"zztest_dean_{key}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name=f"DEAN{key.upper()}", role=role, college_id=college, program_id=program, student_roll=roll,
                 designation="Professor" if role != UserRole.STUDENT else None, mobile="9876543210", gender="Female", father_name="ZZ Father", is_active=True, is_verified=True,
                 must_change_password=False)
        db.add(u)
        await db.flush()
        U[key] = u.id
        if role != UserRole.STUDENT:
            db.add(UserRoleAssignment(user_id=u.id, role=role, college_id=assign_college))
        rt = uuid.uuid4()
        db.add(RefreshToken(id=rt, user_id=u.id, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(), device_info="ZZTEST-dean"))
        await db.commit()
    TOK[key] = create_access_token(str(U[key]), {"sid": str(rt)})


async def _setup():
    settings.ENVIRONMENT = "development"
    async with AsyncSessionLocal() as db:
        c1, c2 = College(name=f"ZZTEST DeanC1 {_TAG}", code=f"ZZTCA{_TAG}"), College(name=f"ZZTEST DeanC2 {_TAG}", code=f"ZZTCB{_TAG}")
        p = Program(name=f"ZZTEST UG {_TAG}", code=f"ZUD{_TAG}", level="UG")
        db.add_all([c1, c2, p])
        await db.flush()
        db.add(CollegeProgram(college_id=c1.id, program_id=p.id))
        await db.commit()
        S.update(c1=c1.id, c2=c2.id, p=p.id)
    await _mk("sa", UserRole.SUPER_ADMIN)
    await _mk("d1", UserRole.DEAN_VETERINARY, assign_college=S["c1"])
    await _mk("d2", UserRole.ASSOCIATE_DEAN, assign_college=S["c2"])
    await _mk("fac1", UserRole.FACULTY, college=S["c1"])
    await _mk("fac2", UserRole.FACULTY, college=S["c2"])
    await _mk("st1", UserRole.STUDENT, college=S["c1"], program=S["p"], roll=f"ZZDN1{_TAG}")
    await _mk("st2", UserRole.STUDENT, college=S["c2"], program=S["p"], roll=f"ZZDN2{_TAG}")
    await _mk("plain", UserRole.LIBRARIAN)        # an account to grant roles to


async def _teardown():
    async with AsyncSessionLocal() as db:
        ids = list(U.values())
        await db.execute(delete(RefreshToken).where(RefreshToken.user_id.in_(ids)))
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(ids)))
        await db.execute(delete(User).where(User.id.in_(ids)))
        await db.execute(delete(College).where(College.id.in_([S["c1"], S["c2"]])))
        await db.execute(delete(Program).where(Program.id == S["p"]))
        await db.commit()


async def t_grant_needs_a_college_and_one_dean_per_college():
    g = lambda **b: _call("POST", f"/auth/users/{U['plain']}/roles", "sa", json=b)   # noqa: E731
    assert (await g(role="dean_fishery")).status_code == 400, "a Dean role needs a college"
    assert (await g(role="dean_fishery", college_id=str(uuid.uuid4()))).status_code == 400, "unknown college"
    assert (await g(role="faculty", college_id=str(S["c1"]))).status_code == 400, "only a Dean role takes a college"
    assert (await g(role="dean_fishery", college_id=str(S["c1"]))).status_code == 409, "college c1 already has a Dean"
    c3 = uuid.uuid4()
    async with AsyncSessionLocal() as db:
        db.add(College(id=c3, name=f"ZZTEST DeanC3 {_TAG}", code=f"ZZTCC{_TAG}"))
        await db.commit()
    S["c3"] = c3
    r = await g(role="dean_fishery", college_id=str(c3))
    assert r.status_code in (200, 201), r.text
    names = [a["college_name"] for a in (await _call("GET", f"/auth/users/{U['plain']}/roles", "sa")).json()["assignments"] if a["role"] == "dean_fishery"]
    assert names == [f"ZZTEST DeanC3 {_TAG}"], names
    async with AsyncSessionLocal() as db:       # the database enforces it too
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id == U["plain"], UserRoleAssignment.role == UserRole.DEAN_FISHERY))
        await db.execute(delete(College).where(College.id == c3))
        await db.commit()


async def t_a_dean_sees_only_their_college():
    for who, mine, other in (("d1", "st1", "st2"), ("d2", "st2", "st1")):
        r = await _call("GET", "/students", who)
        assert r.status_code == 200, r.text
        got = {i["student_id"] if "student_id" in i else i["id"] for i in r.json()["items"]}
        assert str(U[mine]) in got and str(U[other]) not in got, (who, got)
        assert (await _call("GET", f"/students/{U[other]}", who)).status_code == 404, "another college's student"
        assert (await _call("PATCH", f"/students/{U[mine]}", who, json={"first_name": "X"})).status_code == 403, "read-only"
    for who, mine, other in (("d1", "fac1", "fac2"), ("d2", "fac2", "fac1")):
        ids = {x["id"] for x in (await _call("GET", "/auth/users", who)).json()}
        assert str(U[mine]) in ids and str(U[other]) not in ids, (who, ids)
    assert (await _call("POST", "/auth/users", "d1", json={})).status_code in (403, 405, 422) and (await _call("GET", "/auth/users", "fac1")).status_code == 403


async def t_moderation_only_for_a_college_offering_the_programme():
    async with AsyncSessionLocal() as db:
        d1 = (await db.execute(select(UserRoleAssignment).where(UserRoleAssignment.user_id == U["d1"]))).scalar_one()
        d2 = (await db.execute(select(UserRoleAssignment).where(UserRoleAssignment.user_id == U["d2"]))).scalar_one()
        as_user = lambda a: SimpleNamespace(active_role=a.role, active_role_assignment=a)   # noqa: E731
        assert _dean_covers(as_user(d1), d1.college_id) and not _dean_covers(as_user(d2), d1.college_id)
        assert [d.id for d in await _deans(db, d1.college_id)] == [U["d1"]]


async def main():
    print(f"Dean roles - tag {_TAG}")
    await _setup()
    try:
        for name, fn in {
            "GRANT: a Dean role needs a college; one Dean per college; other roles take none": t_grant_needs_a_college_and_one_dean_per_college,
            "SCOPE: a Dean sees only their college's students and faculty, read-only": t_a_dean_sees_only_their_college,
            "MODERATION: only the Dean of a college that offers the programme": t_moderation_only_for_a_college_offering_the_programme,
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
