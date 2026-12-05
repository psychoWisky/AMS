"""SAP Phase 1 (Security Spine) — SAP authentication, session isolation and the central guard.

Drives the REAL FastAPI app through `httpx.ASGITransport` with real endpoints, real JWTs and real PostgreSQL:
  * SAP Administrator / SAP Student login (success, pinning, uniform failure, dummy password hash, no AMS session);
  * ordinary AMS login / refresh refusing SAP administrators and SAP-scoped refresh tokens;
  * SAP refresh (scope-only, rotation, atomic single use, expiry/revocation/missing/invalid, re-validation of the account and
    the pinned role) and logout;
  * fail-closed access tokens: revoked / deleted / foreign / forged sessions, deactivation, role removal and replacement take
    effect on the very next request — never a fallback to another role;
  * the central guard: SAP tokens rejected by every AMS route, AMS tokens rejected by every SAP route, SAP Admin vs SAP
    Student portal separation — proven by a ROUTE SWEEP over every route registered on the application;
  * the mandatory temporary-password change and the session revocation it performs.

Runs against the local development database in `.env` (never production); every row is `zztest_sapauth_`-prefixed and removed
in `finally`. No e-mail is sent by any endpoint exercised here.

Run with:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_auth
"""
import os

# SAP Phase 2: the development simulator router is only mounted when the simulator is configured; enable it so the sweep covers it.
os.environ.setdefault("SAP_PAYMENT_GATEWAY", "simulator")

import asyncio
import hashlib
import logging
import sys
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from fastapi.routing import APIRoute
from jose import jwt as jose_jwt
from sqlalchemy import delete, func, select, update

from app.api.v1.endpoints import sap_auth
from app.core import dependencies as deps
from app.core.config import settings
from app.core.security import create_access_token, create_refresh_token, hash_password
from app.db.base import AsyncSessionLocal, engine
from app.main import app
from app.models.audit import AuditLog
from app.models.user import Department, RefreshToken, User, UserRole, UserRoleAssignment

engine.echo = False
logging.disable(logging.CRITICAL)

_TAG = uuid.uuid4().hex[:6]
_PFX = "zztest_sapauth_"
_DEVICE = "ZZTEST-sapauth"
_PW = "ZZTestPassw0rd1"
_PW_NEW = "ZZTestChanged0042"
_PWH = hash_password(_PW)

SAP, FAC, STU, SUPER = UserRole.SAP_ADMIN, UserRole.FACULTY, UserRole.STUDENT, UserRole.SUPER_ADMIN


class _Results:
    def __init__(self):
        self.passed: list[str] = []
        self.failed: list[tuple[str, str]] = []

    def record(self, name: str, ok: bool, detail: str = "") -> None:
        (self.passed if ok else self.failed).append(name if ok else (name, detail))
        print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


RESULTS = _Results()
S: dict = {}
U: dict[str, uuid.UUID] = {}


# ── helpers ───────────────────────────────────────────────────────────────

def _email(key: str) -> str:
    return f"{_PFX}{key}_{_TAG}@avfu.ac.in"


async def _call(method: str, url: str, token=None, **kw) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        return await c.request(method, url if url.startswith("/api/") else f"/api/v1{url}", headers=headers, **kw)


async def _mk(key: str, role: UserRole, *, assignments=None, must_change=False, active=True, password=True, legacy_only=False) -> uuid.UUID:
    """A synthetic account. `assignments` = list of roles (default: just `role`); `legacy_only` creates NO assignment rows."""
    async with AsyncSessionLocal() as db:
        u = User(email=_email(key), first_name="ZZTEST", last_name=f"SAPAUTH{key}", role=role, is_active=active, is_verified=True,
                 hashed_password=_PWH if password else None, must_change_password=must_change,
                 department_id=S["D1"].id if role in (FAC, UserRole.HOD) else None, student_roll=f"ZZ{_TAG}{key}"[:30] if STU in (assignments or [role]) else None)
        db.add(u)
        await db.flush()
        if not legacy_only:
            for r in (assignments or [role]):
                db.add(UserRoleAssignment(user_id=u.id, role=r, department_id=S["D1"].id if r in (FAC, UserRole.HOD) else None))
        await db.commit()
        U[key] = u.id
    return u.id


async def _ams_session(uid) -> str:
    rt = uuid.uuid4()
    async with AsyncSessionLocal() as db:
        db.add(RefreshToken(id=rt, user_id=uid, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(), device_info=_DEVICE))
        await db.commit()
    return create_access_token(str(uid), {"sid": str(rt)})


async def _sap_login(key: str, portal: str, password: str = _PW, email: str | None = None) -> httpx.Response:
    return await _call("POST", f"/sap/auth/{portal}/login", None, json={"email": email or _email(key), "password": password})


async def _login_ok(key: str, portal: str) -> dict:
    r = await _sap_login(key, portal)
    assert r.status_code == 200, (key, portal, r.status_code, r.text)
    return r.json()


async def _rows(uid, **flt) -> list[RefreshToken]:
    async with AsyncSessionLocal() as db:
        q = select(RefreshToken).where(RefreshToken.user_id == uid)
        if "scope" in flt:
            q = q.where(RefreshToken.scope.is_(None) if flt["scope"] is None else RefreshToken.scope == flt["scope"])
        return list((await db.execute(q)).scalars().all())


async def _sql(stmt) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(stmt)
        await db.commit()


def _claims(tok: str) -> dict:
    return jose_jwt.get_unverified_claims(tok)


async def _setup() -> None:
    async with AsyncSessionLocal() as db:
        S["D1"] = (await db.execute(select(Department).order_by(Department.code).limit(1))).scalars().one()
    await _mk("super", SUPER)
    S["super_tok"] = await _ams_session(U["super"])


async def _teardown() -> None:
    async with AsyncSessionLocal() as db:
        ids = (await db.execute(select(User.id).where(User.email.like(f"{_PFX}%")))).scalars().all()
        if ids:
            await db.execute(delete(AuditLog).where(AuditLog.entity_id.in_([str(i) for i in ids])))
            await db.execute(delete(AuditLog).where(AuditLog.user_id.in_(ids)))
            await db.execute(delete(RefreshToken).where(RefreshToken.user_id.in_(ids)))
            await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(ids)))
            await db.execute(delete(User).where(User.id.in_(ids)))
        await db.execute(delete(RefreshToken).where(RefreshToken.device_info == _DEVICE))
        await db.commit()


async def _run(name, fn):
    try:
        await fn()
        RESULTS.record(name, True)
    except Exception as e:  # noqa: BLE001
        RESULTS.record(name, False, f"{type(e).__name__}: {e}")


# ═══ 1. SAP login ═════════════════════════════════════════════════════════════

async def t_admin_login_success_pins_sap_admin_and_creates_only_a_sap_session():
    uid = await _mk("adm1", SAP)
    b = await _login_ok("adm1", "admin")
    assert b["portal"] == "admin" and b["token_type"] == "bearer"
    assert set(b) == {"access_token", "refresh_token", "token_type", "portal", "user"}, sorted(b)
    assert set(b["user"]) == {"id", "email", "full_name", "portal", "must_change_password"}, sorted(b["user"])
    ac, rc = _claims(b["access_token"]), _claims(b["refresh_token"])
    assert ac["scope"] == "sap" and ac["type"] == "access" and ac["sub"] == str(uid)
    assert rc["scope"] == "sap" and rc["type"] == "refresh" and rc["jti"]
    rows = await _rows(uid)
    assert len(rows) == 1 and rows[0].scope == "sap" and str(rows[0].id) == ac["sid"] and not rows[0].is_revoked
    assert rows[0].token_hash == hashlib.sha256(b["refresh_token"].encode()).hexdigest()
    async with AsyncSessionLocal() as db:
        pinned = await db.get(UserRoleAssignment, rows[0].active_role_assignment_id)
    assert pinned.role == SAP and pinned.user_id == uid
    assert not await _rows(uid, scope=None), "no ordinary AMS session was created"
    assert (await _call("GET", "/sap/admin/overview", b["access_token"])).status_code == 200


async def t_student_login_success_pins_student_and_exposes_no_staff_data():
    uid = await _mk("stu1", STU)
    b = await _login_ok("stu1", "student")
    assert b["portal"] == "student"
    assert set(b["user"]) == {"id", "email", "full_name", "portal", "must_change_password", "student_roll"}, sorted(b["user"])
    row = (await _rows(uid, scope="sap"))[0]
    async with AsyncSessionLocal() as db:
        assert (await db.get(UserRoleAssignment, row.active_role_assignment_id)).role == STU
    assert not await _rows(uid, scope=None)
    r = await _call("GET", "/sap/student/overview", b["access_token"])
    assert r.status_code == 200 and r.json()["portal"] == "student"


async def t_staff_who_is_also_a_student_is_pinned_to_the_student_assignment():
    uid = await _mk("stf1", FAC, assignments=[FAC, STU])
    b = await _login_ok("stf1", "student")
    txt = str(b)
    assert "faculty" not in txt.lower() and "assigned_roles" not in txt and "department" not in txt
    row = (await _rows(uid, scope="sap"))[0]
    async with AsyncSessionLocal() as db:
        assert (await db.get(UserRoleAssignment, row.active_role_assignment_id)).role == STU
    assert (await _call("GET", "/sap/student/overview", b["access_token"])).status_code == 200
    assert (await _call("GET", "/sap/admin/overview", b["access_token"])).status_code == 403
    # ...and the same account cannot use the administrator portal
    assert (await _sap_login("stf1", "admin")).status_code == 401


async def t_legacy_only_student_and_legacy_only_admin_can_sign_in():
    await _mk("lgs", STU, legacy_only=True)
    assert (await _sap_login("lgs", "student")).status_code == 200
    await _mk("lga", SAP, legacy_only=True)
    assert (await _sap_login("lga", "admin")).status_code == 200


async def t_login_failures_are_uniform_and_create_no_session():
    await _mk("f_adm", SAP)
    await _mk("f_adm_off", SAP, active=False)
    await _mk("f_stu", STU)
    await _mk("f_stu_off", STU, active=False)
    await _mk("f_fac", FAC)
    await _mk("f_nopw", STU, password=False)
    cases = [
        ("unknown e-mail", "student", "f_stu", _PW, _email("does_not_exist")),
        ("wrong password (student)", "student", "f_stu", "WrongPassw0rd!", None),
        ("wrong password (admin)", "admin", "f_adm", "WrongPassw0rd!", None),
        ("inactive student, right password", "student", "f_stu_off", _PW, None),
        ("inactive admin, right password", "admin", "f_adm_off", _PW, None),
        ("faculty at the admin portal", "admin", "f_fac", _PW, None),
        ("faculty at the student portal", "student", "f_fac", _PW, None),
        ("admin at the student portal", "student", "f_adm", _PW, None),
        ("student at the admin portal", "admin", "f_stu", _PW, None),
        ("account without a password", "student", "f_nopw", _PW, None),
    ]
    seen = set()
    for why, portal, key, pw, email in cases:
        r = await _sap_login(key, portal, pw, email)
        assert r.status_code == 401, (why, r.status_code, r.text)
        seen.add((r.status_code, r.text))
    assert len(seen) == 1, f"every failure must be byte-identical, got {seen}"
    assert (await _call("POST", "/sap/auth/student/login", None, json={"email": "not-an-email", "password": "x"})).status_code == 422
    for key in ("f_adm", "f_adm_off", "f_stu", "f_stu_off", "f_fac", "f_nopw"):
        assert not await _rows(U[key]), f"{key}: a failed login created a session"


async def t_dummy_password_hash_is_verified_when_the_account_is_missing():
    calls: list[str] = []
    real = sap_auth.verify_password

    def spy(plain, hashed):
        calls.append(hashed)
        return real(plain, hashed)

    await _mk("dh_stu", STU)
    await _mk("dh_nopw", STU, password=False)
    sap_auth.verify_password = spy
    try:
        r1 = await _sap_login("x", "student", "AnyPassw0rd!", _email("no_such_user"))
        n_unknown, h_unknown = len(calls), calls[:]
        r2 = await _sap_login("dh_nopw", "student")
        n_nopw = len(calls) - n_unknown
        r3 = await _sap_login("dh_stu", "student", "WrongPassw0rd!")
        n_wrong = len(calls) - n_unknown - n_nopw
    finally:
        sap_auth.verify_password = real
    assert r1.status_code == r2.status_code == r3.status_code == 401
    assert (n_unknown, n_nopw, n_wrong) == (1, 1, 1), "exactly one bcrypt verification on every failing path"
    assert h_unknown[0] and h_unknown[0].startswith("$2"), "an unknown e-mail is verified against a real (dummy) bcrypt hash"
    assert h_unknown[0] != _PWH


# ═══ 2. AMS endpoints vs SAP accounts / sessions ══════════════════════════════

async def t_ams_login_refuses_sap_admin_without_creating_a_session():
    uid = await _mk("ams_adm", SAP)
    r = await _call("POST", "/auth/login", None, json={"email": _email("ams_adm"), "password": _PW})
    assert r.status_code == 403 and "SAP Administrator" in r.json()["detail"], (r.status_code, r.text)
    assert not await _rows(uid), "the refused AMS login created no session of any scope"
    # a wrong password still gives the ordinary AMS 401 (the 403 reveals nothing to someone without the password)
    assert (await _call("POST", "/auth/login", None, json={"email": _email("ams_adm"), "password": "WrongPassw0rd!"})).status_code == 401
    # ordinary accounts are unaffected
    await _mk("ams_fac", FAC)
    assert (await _call("POST", "/auth/login", None, json={"email": _email("ams_fac"), "password": _PW})).status_code == 200
    await _mk("ams_stu", STU)
    assert (await _call("POST", "/auth/login", None, json={"email": _email("ams_stu"), "password": _PW})).status_code == 200


async def t_ams_refresh_rejects_a_sap_refresh_token_and_does_not_consume_it():
    uid = await _mk("xr1", STU)
    b = await _login_ok("xr1", "student")
    r = await _call("POST", "/auth/refresh", None, json={"refresh_token": b["refresh_token"]})
    assert r.status_code == 401, (r.status_code, r.text)
    assert not (await _rows(uid, scope="sap"))[0].is_revoked, "the SAP session was not consumed by the AMS refresh attempt"
    assert (await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": b["refresh_token"]})).status_code == 200


async def t_sap_refresh_rejects_an_ams_refresh_token():
    uid = await _mk("xr2", STU)
    login = await _call("POST", "/auth/login", None, json={"email": _email("xr2"), "password": _PW})
    assert login.status_code == 200
    ams_refresh = login.json()["refresh_token"]
    r = await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": ams_refresh})
    assert r.status_code == 401, (r.status_code, r.text)
    assert not (await _rows(uid, scope=None))[0].is_revoked, "the AMS session was not consumed"
    # an AMS refresh token forged with a scope claim but not stored as a SAP session is refused too
    fake = create_refresh_token(str(uid), {"scope": "sap", "jti": uuid.uuid4().hex})
    assert (await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": fake})).status_code == 401


async def t_an_ams_token_never_yields_a_sap_token_and_vice_versa():
    await _mk("iso1", STU)
    ams = await _call("POST", "/auth/login", None, json={"email": _email("iso1"), "password": _PW})
    sap = await _login_ok("iso1", "student")
    # AMS tokens on SAP routes
    for url in ("/sap/auth/me", "/sap/student/overview", "/sap/admin/overview"):
        assert (await _call("GET", url, ams.json()["access_token"])).status_code == 403, url
    assert (await _call("POST", "/sap/auth/logout", ams.json()["access_token"])).status_code == 403
    # SAP tokens on AMS routes
    for url in ("/auth/me", "/auth/users", "/notifications"):
        assert (await _call("GET", url, sap["access_token"])).status_code == 403, url
    assert (await _call("POST", "/auth/logout", sap["access_token"], json={"refresh_token": sap["refresh_token"]})).status_code == 403
    assert (await _call("POST", "/auth/switch-role", sap["access_token"], json={"assignment_id": str(uuid.uuid4())})).status_code == 403


# ═══ 3. SAP refresh and logout ════════════════════════════════════════════════

async def t_sap_refresh_rotates_preserves_scope_and_pin_and_kills_the_old_token():
    uid = await _mk("rf1", STU, assignments=[STU, FAC])
    b = await _login_ok("rf1", "student")
    r = await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": b["refresh_token"]})
    assert r.status_code == 200, r.text
    n = r.json()
    assert n["portal"] == "student" and n["access_token"] != b["access_token"] and n["refresh_token"] != b["refresh_token"]
    assert _claims(n["access_token"])["scope"] == "sap" and _claims(n["refresh_token"])["scope"] == "sap"
    rows = {str(x.id): x for x in await _rows(uid, scope="sap")}
    old, new = rows[_claims(b["access_token"])["sid"]], rows[_claims(n["access_token"])["sid"]]
    assert old.is_revoked and not new.is_revoked and new.active_role_assignment_id == old.active_role_assignment_id and new.scope == "sap"
    assert not await _rows(uid, scope=None)
    assert (await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": b["refresh_token"]})).status_code == 401, "reuse of the rotated token"
    assert (await _call("GET", "/sap/student/overview", n["access_token"])).status_code == 200


async def t_sap_refresh_tokens_issued_in_the_same_second_do_not_collide():
    await _mk("rf2", STU)
    b = await _login_ok("rf2", "student")
    toks = [b["refresh_token"]]
    for _ in range(3):
        r = await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": toks[-1]})
        assert r.status_code == 200, r.text
        toks.append(r.json()["refresh_token"])
    assert len(set(toks)) == 4


async def t_concurrent_refresh_of_one_token_succeeds_exactly_once():
    uid = await _mk("rf3", STU)
    b = await _login_ok("rf3", "student")
    rs = await asyncio.gather(*[_call("POST", "/sap/auth/refresh", None, json={"refresh_token": b["refresh_token"]}) for _ in range(4)])
    codes = sorted(r.status_code for r in rs)
    assert codes == [200, 401, 401, 401], codes
    live = [x for x in await _rows(uid, scope="sap") if not x.is_revoked]
    assert len(live) == 1, "exactly one live session remains"


async def t_sap_refresh_rejects_invalid_revoked_expired_missing_tokens():
    uid = await _mk("rf4", STU)
    b = await _login_ok("rf4", "student")
    other = await _login_ok("rf4", "student")
    sid = _claims(b["access_token"])["sid"]
    bad = {
        "garbage": "garbage",
        "an access token": b["access_token"],
        "signed but never stored": create_refresh_token(str(uid), {"scope": "sap", "jti": uuid.uuid4().hex}),
        "wrong signature": jose_jwt.encode({"sub": str(uid), "type": "refresh", "scope": "sap", "exp": datetime.now(timezone.utc) + timedelta(days=1)}, "not-the-secret", algorithm="HS256"),
        "no scope claim": create_refresh_token(str(uid)),
    }
    for why, tok in bad.items():
        r = await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": tok})
        assert r.status_code == 401, (why, r.status_code, r.text)
    # revoked row
    await _sql(update(RefreshToken).where(RefreshToken.id == sid).values(is_revoked=True))
    assert (await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": b["refresh_token"]})).status_code == 401
    # expired: the stored session is older than the refresh lifetime
    await _sql(update(RefreshToken).where(RefreshToken.id == _claims(other["access_token"])["sid"]).values(
        created_at=datetime.now(timezone.utc) - timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS, hours=1)))
    assert (await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": other["refresh_token"]})).status_code == 401
    # an expired JWT
    expired = jose_jwt.encode({"sub": str(uid), "type": "refresh", "scope": "sap", "exp": datetime.now(timezone.utc) - timedelta(seconds=5)}, settings.SECRET_KEY, algorithm="HS256")
    assert (await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": expired})).status_code == 401
    # a refresh token presented by another user's id claim
    victim = await _mk("rf4v", STU)
    c = await _login_ok("rf4v", "student")
    forged = create_refresh_token(str(uid), {"scope": "sap", "jti": uuid.uuid4().hex})
    await _sql(update(RefreshToken).where(RefreshToken.id == _claims(c["access_token"])["sid"]).values(token_hash=hashlib.sha256(forged.encode()).hexdigest()))
    assert (await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": forged})).status_code == 401, "token user must equal the session's user"


async def t_sap_refresh_revalidates_the_account_and_the_pinned_role():
    # deactivated account
    uid = await _mk("rv1", STU)
    b = await _login_ok("rv1", "student")
    await _sql(update(User).where(User.id == uid).values(is_active=False))
    assert (await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": b["refresh_token"]})).status_code == 401
    assert all(x.is_revoked for x in await _rows(uid, scope="sap")), "a refused refresh leaves the session revoked"
    # pinned STUDENT assignment removed (the account keeps a faculty role: no fallback to it)
    uid2 = await _mk("rv2", STU, assignments=[STU, FAC])
    b2 = await _login_ok("rv2", "student")
    await _sql(delete(UserRoleAssignment).where(UserRoleAssignment.user_id == uid2, UserRoleAssignment.role == STU))
    assert (await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": b2["refresh_token"]})).status_code == 401
    assert not any(x.scope is None for x in await _rows(uid2)), "no AMS session was created from a SAP refresh"
    # administrator who lost SAP_ADMIN
    uid3 = await _mk("rv3", SAP)
    b3 = await _login_ok("rv3", "admin")
    await _sql(delete(UserRoleAssignment).where(UserRoleAssignment.user_id == uid3))
    await _sql(update(User).where(User.id == uid3).values(role=FAC))
    assert (await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": b3["refresh_token"]})).status_code == 401


async def t_logout_revokes_the_session_and_the_access_token_dies_immediately():
    uid = await _mk("lo1", STU)
    b = await _login_ok("lo1", "student")
    other = await _login_ok("lo1", "student")
    assert (await _call("GET", "/sap/student/overview", b["access_token"])).status_code == 200
    r = await _call("POST", "/sap/auth/logout", b["access_token"])
    assert r.status_code == 200, r.text
    for method, url in (("GET", "/sap/student/overview"), ("GET", "/sap/auth/me"), ("POST", "/sap/auth/logout")):
        assert (await _call(method, url, b["access_token"])).status_code == 401, url
    assert (await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": b["refresh_token"]})).status_code == 401
    assert (await _call("GET", "/sap/student/overview", other["access_token"])).status_code == 200, "a second session is unaffected"
    assert not await _rows(uid, scope=None)


# ═══ 4. Fail-closed access tokens ═════════════════════════════════════════════

async def t_access_token_fails_closed_on_missing_revoked_foreign_or_forged_sessions():
    uid = await _mk("fc1", STU, assignments=[STU, FAC])
    b = await _login_ok("fc1", "student")
    tok, sid = b["access_token"], _claims(b["access_token"])["sid"]
    assert (await _call("GET", "/sap/student/overview", tok)).status_code == 200
    # no sid / unknown sid / malformed sid / foreign user's session / AMS session id / forged signature / expired / garbage
    other = await _mk("fc1o", STU)
    ob = await _login_ok("fc1o", "student")
    ams_sid = uuid.uuid4()
    await _sql(RefreshToken.__table__.insert().values(id=ams_sid, user_id=uid, token_hash=uuid.uuid4().hex * 2, device_info=_DEVICE))
    forged_ok_sig = lambda claims: create_access_token(str(uid), claims)  # noqa: E731
    bad = {
        "no sid": forged_ok_sig({"scope": "sap"}),
        "unknown sid": forged_ok_sig({"scope": "sap", "sid": str(uuid.uuid4())}),
        "malformed sid": forged_ok_sig({"scope": "sap", "sid": "not-a-uuid"}),
        "another user's SAP session": forged_ok_sig({"scope": "sap", "sid": _claims(ob["access_token"])["sid"]}),
        "an AMS session id with scope=sap": forged_ok_sig({"scope": "sap", "sid": str(ams_sid)}),
        "bad signature": jose_jwt.encode({"sub": str(uid), "type": "access", "scope": "sap", "sid": sid, "exp": datetime.now(timezone.utc) + timedelta(minutes=5)}, "nope", algorithm="HS256"),
        "expired": jose_jwt.encode({"sub": str(uid), "type": "access", "scope": "sap", "sid": sid, "exp": datetime.now(timezone.utc) - timedelta(seconds=5)}, settings.SECRET_KEY, algorithm="HS256"),
        "garbage": "garbage",
    }
    for why, t in bad.items():
        r = await _call("GET", "/sap/student/overview", t)
        assert r.status_code == 401, (why, r.status_code, r.text)
    assert (await _call("GET", "/sap/student/overview")).status_code in (401, 403)
    # revoked session: NO fallback to the user's other (faculty) role or default assignment
    await _sql(update(RefreshToken).where(RefreshToken.id == sid).values(is_revoked=True))
    assert (await _call("GET", "/sap/student/overview", tok)).status_code == 401
    # session row deleted
    c = await _login_ok("fc1", "student")
    await _sql(delete(RefreshToken).where(RefreshToken.id == _claims(c["access_token"])["sid"]))
    assert (await _call("GET", "/sap/student/overview", c["access_token"])).status_code == 401
    # session older than the refresh lifetime
    d = await _login_ok("fc1", "student")
    await _sql(update(RefreshToken).where(RefreshToken.id == _claims(d["access_token"])["sid"]).values(
        created_at=datetime.now(timezone.utc) - timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS, hours=1)))
    assert (await _call("GET", "/sap/student/overview", d["access_token"])).status_code == 401
    del other


async def t_access_token_dies_immediately_on_deactivation_and_role_loss():
    # deactivation
    uid = await _mk("rl1", STU)
    b = await _login_ok("rl1", "student")
    assert (await _call("GET", "/sap/student/overview", b["access_token"])).status_code == 200
    await _sql(update(User).where(User.id == uid).values(is_active=False))
    assert (await _call("GET", "/sap/student/overview", b["access_token"])).status_code == 401
    # student assignment removed through the real endpoint (account keeps faculty)
    uid2 = await _mk("rl2", FAC, assignments=[FAC, STU])
    b2 = await _login_ok("rl2", "student")
    assert (await _call("GET", "/sap/student/overview", b2["access_token"])).status_code == 200
    r = await _call("DELETE", f"/auth/users/{uid2}/roles/student", S["super_tok"])
    assert r.status_code == 200, r.text
    assert (await _call("GET", "/sap/student/overview", b2["access_token"])).status_code == 401, "no fallback to faculty"
    assert (await _call("GET", "/sap/auth/me", b2["access_token"])).status_code == 401
    # administrator converted away from SAP_ADMIN through the real replace-role endpoint
    uid3 = await _mk("rl3", SAP)
    b3 = await _login_ok("rl3", "admin")
    assert (await _call("GET", "/sap/admin/overview", b3["access_token"])).status_code == 200
    r = await _call("POST", f"/auth/users/{uid3}/roles/replace", S["super_tok"], json={"from_role": "sap_admin", "to_role": "librarian"})
    assert r.status_code == 200, r.text
    assert (await _call("GET", "/sap/admin/overview", b3["access_token"])).status_code == 401
    assert (await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": b3["refresh_token"]})).status_code == 401
    # a STUDENT account converted INTO SAP_ADMIN: its old SAP student token and its AMS token both die
    uid4 = await _mk("rl4", STU)
    sb = await _login_ok("rl4", "student")
    ams = await _ams_session(uid4)
    assert (await _call("GET", "/auth/me", ams)).status_code == 200
    r = await _call("POST", f"/auth/users/{uid4}/roles/replace", S["super_tok"], json={"from_role": "student", "to_role": "sap_admin"})
    assert r.status_code == 200, r.text
    assert (await _call("GET", "/sap/student/overview", sb["access_token"])).status_code == 401
    r = await _call("GET", "/auth/me", ams)
    assert r.status_code == 403, "a pre-conversion AMS access token is refused by the central guard"
    assert (await _sap_login("rl4", "admin")).status_code == 200 and (await _sap_login("rl4", "student")).status_code == 401


async def t_deactivated_and_removed_roles_cannot_be_reached_through_a_fresh_login():
    uid = await _mk("fl1", STU, assignments=[STU, FAC])
    await _sql(delete(UserRoleAssignment).where(UserRoleAssignment.user_id == uid, UserRoleAssignment.role == STU))
    assert (await _sap_login("fl1", "student")).status_code == 401


# ═══ 5. Portal separation ═════════════════════════════════════════════════════

async def t_portals_are_separated_in_both_directions():
    await _mk("ps_a", SAP)
    await _mk("ps_s", STU)
    a, s = await _login_ok("ps_a", "admin"), await _login_ok("ps_s", "student")
    assert (await _call("GET", "/sap/admin/overview", a["access_token"])).status_code == 200
    assert (await _call("GET", "/sap/student/overview", s["access_token"])).status_code == 200
    r = await _call("GET", "/sap/student/overview", a["access_token"])
    assert r.status_code == 403 and "Student" in r.json()["detail"], (r.status_code, r.text)
    r = await _call("GET", "/sap/admin/overview", s["access_token"])
    assert r.status_code == 403 and "Administrator" in r.json()["detail"], (r.status_code, r.text)
    for tok in (a["access_token"], s["access_token"]):
        assert (await _call("GET", "/sap/auth/me", tok)).status_code == 200
    assert (await _call("GET", "/sap/auth/me", a["access_token"])).json()["portal"] == "admin"
    assert (await _call("GET", "/sap/auth/me", s["access_token"])).json()["portal"] == "student"


async def t_multiple_sap_admins_can_hold_independent_sessions():
    await _mk("ma1", SAP)
    await _mk("ma2", SAP)
    t1, t2 = (await _login_ok("ma1", "admin"))["access_token"], (await _login_ok("ma2", "admin"))["access_token"]
    assert (await _call("GET", "/sap/admin/overview", t1)).status_code == 200 and (await _call("GET", "/sap/admin/overview", t2)).status_code == 200
    await _call("POST", "/sap/auth/logout", t1)
    assert (await _call("GET", "/sap/admin/overview", t1)).status_code == 401 and (await _call("GET", "/sap/admin/overview", t2)).status_code == 200


# ═══ 6. Temporary password / change-password ═════════════════════════════════

async def t_temporary_password_blocks_every_route_but_change_password_and_housekeeping():
    uid = await _mk("tp1", STU, must_change=True)
    b = await _login_ok("tp1", "student")
    assert b["user"]["must_change_password"] is True
    r = await _call("GET", "/sap/student/overview", b["access_token"])
    assert r.status_code == 403 and r.json()["detail"]["code"] == "password_change_required", (r.status_code, r.text)
    assert (await _call("GET", "/sap/auth/me", b["access_token"])).json()["must_change_password"] is True
    assert (await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": b["refresh_token"]})).status_code == 200, "refresh does not bypass or break the gate"
    # an administrator with a temporary password is gated the same way
    await _mk("tp1a", SAP, must_change=True)
    ba = await _login_ok("tp1a", "admin")
    assert (await _call("GET", "/sap/admin/overview", ba["access_token"])).status_code == 403
    del uid


async def t_change_password_validation_and_success_flow():
    uid = await _mk("tp2", STU, must_change=True)
    b = await _login_ok("tp2", "student")
    second = await _login_ok("tp2", "student")        # another SAP session
    ams = await _call("POST", "/auth/login", None, json={"email": _email("tp2"), "password": _PW})   # and an AMS session
    assert ams.status_code == 200
    tok = b["access_token"]
    cp = lambda **kw: _call("POST", "/sap/auth/change-password", tok, json=kw)  # noqa: E731
    assert (await cp(current_password="Wrong0ldPassw", new_password=_PW_NEW, confirm_password=_PW_NEW)).status_code == 400
    assert (await cp(current_password=_PW, new_password=_PW_NEW, confirm_password="Mismatch0042")).status_code == 422
    assert (await cp(current_password=_PW, new_password="short", confirm_password="short")).status_code == 422
    assert (await cp(current_password=_PW, new_password=_PW, confirm_password=_PW)).status_code == 422, "must differ from the current password"
    assert (await _call("GET", "/sap/student/overview", tok)).status_code == 403, "failed attempts do not lift the gate"
    r = await cp(current_password=_PW, new_password=_PW_NEW, confirm_password=_PW_NEW)
    assert r.status_code == 200 and r.json()["other_sessions_revoked"] == 2, (r.status_code, r.text)
    assert (await _call("GET", "/sap/student/overview", tok)).status_code == 200, "the current session continues, gate lifted"
    assert (await _call("GET", "/sap/student/overview", second["access_token"])).status_code == 401, "other SAP sessions revoked"
    assert (await _call("POST", "/sap/auth/refresh", None, json={"refresh_token": second["refresh_token"]})).status_code == 401
    assert (await _call("POST", "/auth/refresh", None, json={"refresh_token": ams.json()["refresh_token"]})).status_code == 401, "AMS refresh token revoked"
    async with AsyncSessionLocal() as db:
        u = await db.get(User, uid)
        assert u.must_change_password is False
    assert (await _sap_login("tp2", "student", _PW)).status_code == 401, "old password no longer works"
    assert (await _sap_login("tp2", "student", _PW_NEW)).status_code == 200
    assert (await _call("POST", "/auth/login", None, json={"email": _email("tp2"), "password": _PW_NEW})).status_code == 200, "one shared credential"


async def t_change_password_revalidates_the_session_and_role():
    uid = await _mk("tp3", STU, must_change=True)
    b = await _login_ok("tp3", "student")
    body = {"current_password": _PW, "new_password": _PW_NEW, "confirm_password": _PW_NEW}
    ams = await _ams_session(uid)
    assert (await _call("POST", "/sap/auth/change-password", ams, json=body)).status_code == 403, "an AMS token cannot change the password here"
    assert (await _call("POST", "/sap/auth/change-password", None, json=body)).status_code in (401, 403)
    await _sql(delete(UserRoleAssignment).where(UserRoleAssignment.user_id == uid))
    assert (await _call("POST", "/sap/auth/change-password", b["access_token"], json=body)).status_code == 401, "pinned role is gone"
    async with AsyncSessionLocal() as db:
        u = await db.get(User, uid)
        assert u.must_change_password is True and u.hashed_password == _PWH, "nothing changed"
    uid2 = await _mk("tp3b", STU)
    b2 = await _login_ok("tp3b", "student")
    await _sql(update(RefreshToken).where(RefreshToken.user_id == uid2).values(is_revoked=True))
    assert (await _call("POST", "/sap/auth/change-password", b2["access_token"], json=body)).status_code == 401, "revoked session"


# ═══ 7. Route sweep ═══════════════════════════════════════════════════════════

def _flatten(dependant) -> set:
    out = set()
    for d in dependant.dependencies:
        out.add(d.call)
        out |= _flatten(d)
    return out


def _routes():
    for r in app.routes:
        if isinstance(r, APIRoute):
            calls = _flatten(r.dependant)
            kind = "ams" if deps.get_current_user in calls else "sap" if deps.get_sap_user in calls else "public"
            for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
                yield m, r.path, kind


# Routes that deliberately have no authentication dependency. A route added later that is neither authenticated nor listed
# here fails the sweep, so a new public route is a conscious decision.
_PUBLIC = {
    ("POST", "/api/v1/auth/login"), ("POST", "/api/v1/auth/login/verify"), ("POST", "/api/v1/auth/refresh"), ("POST", "/api/v1/sap/auth/login/verify"),
    ("POST", "/api/v1/sap/auth/login"), ("POST", "/api/v1/sap/auth/admin/login"), ("POST", "/api/v1/sap/auth/student/login"), ("POST", "/api/v1/sap/auth/finance/login"), ("POST", "/api/v1/sap/auth/refresh"),
    ("POST", "/api/v1/admission/apply"), ("GET", "/api/v1/admission/programs"),   # public admission form + its dropdown
    ("GET", "/api/v1/courses/category-values"),                                    # constant enum listing (no data)
    ("GET", "/health"),
    # SAP Phase 2 payment gateway endpoints: authenticated by the gateway adapter's signature check, never by a session; neither can confirm a payment.
    ("POST", "/api/v1/sap/payments/callback/{gateway}"), ("GET", "/api/v1/sap/payments/return/{gateway}"), ("POST", "/api/v1/sap/payments/return/{gateway}"),
}


async def t_route_sweep_every_route_is_isolated_between_ams_and_sap():
    routes = list(_routes())
    assert len(routes) > 200, len(routes)
    pub = {(m, p) for m, p, k in routes if k == "public"}
    unexpected = pub - _PUBLIC
    assert not unexpected, f"routes with no authentication dependency that are not on the allowlist: {sorted(unexpected)}"
    assert pub == _PUBLIC, f"allowlisted routes that no longer exist or became authenticated: {sorted(_PUBLIC - pub)}"

    await _mk("sw_a", SAP)
    await _mk("sw_s", STU)
    await _mk("sw_f", FAC, assignments=[FAC, STU])
    adm = (await _login_ok("sw_a", "admin"))["access_token"]
    stu = (await _login_ok("sw_s", "student"))["access_token"]
    stf = (await _login_ok("sw_f", "student"))["access_token"]
    await _mk("sw_fin", UserRole.SAP_FINANCE)                      # SAP Phase 4: the Finance & Accounts portal
    fin = (await _login_ok("sw_fin", "finance"))["access_token"]
    ams_tok = S["super_tok"]
    sid = "00000000-0000-0000-0000-000000000001"

    def fill(path):
        out = path
        while "{" in out:
            a, b = out.index("{"), out.index("}")
            out = out[:a] + sid + out[b + 1:]
        return out

    async def hit(method, path, tok):
        kw = {"json": {}} if method in ("POST", "PUT", "PATCH") else {}
        return await _call(method, fill(path), tok, **kw)

    bad: list[str] = []
    n_ams = n_sap = 0
    for method, path, kind in routes:
        if kind == "ams":
            n_ams += 1
            for label, tok in (("SAP admin", adm), ("SAP student", stu), ("SAP student who is also faculty", stf), ("SAP finance", fin)):
                r = await hit(method, path, tok)
                if r.status_code != 403:
                    bad.append(f"{label} token on AMS route {method} {path} -> {r.status_code}")
        elif kind == "sap":
            n_sap += 1
            r = await hit(method, path, ams_tok)
            if r.status_code != 403:
                bad.append(f"AMS token on SAP route {method} {path} -> {r.status_code}")
            if "/sap/auth/" in path:
                continue                                  # session housekeeping is shared by both portals
            if "/sap/admin/" in path:
                for label, tok in (("SAP student", stu), ("SAP student who is also faculty", stf), ("SAP finance", fin)):
                    r = await hit(method, path, tok)
                    if r.status_code != 403:
                        bad.append(f"{label} token on SAP admin route {method} {path} -> {r.status_code}")
            if "/sap/student/" in path:
                for label, tok in (("SAP admin", adm), ("SAP finance", fin)):
                    r = await hit(method, path, tok)
                    if r.status_code != 403:
                        bad.append(f"{label} token on SAP student route {method} {path} -> {r.status_code}")
            if "/sap/finance/" in path:                       # Finance & Accounts routes: neither the administrator nor a student may use them
                for label, tok in (("SAP admin", adm), ("SAP student", stu), ("SAP student who is also faculty", stf)):
                    r = await hit(method, path, tok)
                    if r.status_code != 403:
                        bad.append(f"{label} token on SAP finance route {method} {path} -> {r.status_code}")
    assert not bad, "\n".join(bad[:25])
    assert n_ams > 150 and n_sap >= 100, (n_ams, n_sap)
    print(f"      route sweep: {n_ams} AMS-authenticated routes, {n_sap} SAP routes, {len(pub)} public routes")


TESTS = [
    ("login: SAP admin succeeds, pinned to SAP_ADMIN, SAP-scoped session only", t_admin_login_success_pins_sap_admin_and_creates_only_a_sap_session),
    ("login: SAP student succeeds, pinned to STUDENT, minimal response", t_student_login_success_pins_student_and_exposes_no_staff_data),
    ("login: staff who is also a student is pinned to STUDENT, no staff data", t_staff_who_is_also_a_student_is_pinned_to_the_student_assignment),
    ("login: legacy-only (no assignment rows) accounts work", t_legacy_only_student_and_legacy_only_admin_can_sign_in),
    ("login: every failure is one uniform 401 and creates no session", t_login_failures_are_uniform_and_create_no_session),
    ("login: dummy bcrypt hash verified for missing accounts", t_dummy_password_hash_is_verified_when_the_account_is_missing),
    ("AMS login refuses a SAP admin (403) and creates no session", t_ams_login_refuses_sap_admin_without_creating_a_session),
    ("AMS refresh rejects a SAP refresh token without consuming it", t_ams_refresh_rejects_a_sap_refresh_token_and_does_not_consume_it),
    ("SAP refresh rejects an AMS refresh token", t_sap_refresh_rejects_an_ams_refresh_token),
    ("AMS tokens are refused on SAP routes and SAP tokens on AMS routes", t_an_ams_token_never_yields_a_sap_token_and_vice_versa),
    ("SAP refresh rotates, preserves scope and pin, kills the old token", t_sap_refresh_rotates_preserves_scope_and_pin_and_kills_the_old_token),
    ("SAP refresh tokens issued in the same second do not collide", t_sap_refresh_tokens_issued_in_the_same_second_do_not_collide),
    ("SAP refresh: concurrent use of one token succeeds exactly once", t_concurrent_refresh_of_one_token_succeeds_exactly_once),
    ("SAP refresh rejects invalid / revoked / expired / missing / foreign tokens", t_sap_refresh_rejects_invalid_revoked_expired_missing_tokens),
    ("SAP refresh re-validates the account and the pinned role", t_sap_refresh_revalidates_the_account_and_the_pinned_role),
    ("logout revokes the session; the access token dies immediately", t_logout_revokes_the_session_and_the_access_token_dies_immediately),
    ("access token fails closed (missing/revoked/foreign/forged/expired session)", t_access_token_fails_closed_on_missing_revoked_foreign_or_forged_sessions),
    ("access token dies immediately on deactivation, role removal and replace-role", t_access_token_dies_immediately_on_deactivation_and_role_loss),
    ("a removed student role cannot be reached through a fresh login", t_deactivated_and_removed_roles_cannot_be_reached_through_a_fresh_login),
    ("portals are separated in both directions", t_portals_are_separated_in_both_directions),
    ("multiple SAP admins hold independent sessions", t_multiple_sap_admins_can_hold_independent_sessions),
    ("temporary password gates every route but change-password/housekeeping", t_temporary_password_blocks_every_route_but_change_password_and_housekeeping),
    ("change-password: validation, success, session revocation, shared credential", t_change_password_validation_and_success_flow),
    ("change-password re-validates the session and the role", t_change_password_revalidates_the_session_and_role),
    ("ROUTE SWEEP: every route isolated between AMS and SAP, Admin and Student", t_route_sweep_every_route_is_isolated_between_ams_and_sap),
]


async def main() -> int:
    print(f"SAP auth — tag {_TAG}")
    try:
        await _setup()
        for name, fn in TESTS:
            await _run(name, fn)
    finally:
        await _teardown()
        async with AsyncSessionLocal() as db:
            left = (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"{_PFX}%")))).scalar_one()
            left_rt = (await db.execute(select(func.count()).select_from(RefreshToken).where(RefreshToken.device_info == _DEVICE))).scalar_one()
        print(f"cleanup: {left} leftover {_PFX} users, {left_rt} leftover sessions")
    print(f"\n{len(RESULTS.passed)} passed, {len(RESULTS.failed)} failed")
    for n, d in RESULTS.failed:
        print(f"  FAILED: {n} — {d}")
    return 1 if RESULTS.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
