"""Characterization tests for the EXISTING AMS authentication lifecycle.

SAP Phase 1 (Security Spine), Checkpoint A. This file pins what the AMS auth
code does TODAY — login, refresh, logout, password change, role switching and
the access-token resolution in `get_current_user` — so that the later,
deliberately small changes to shared authentication code (Checkpoints B-F) can
be proven not to change ordinary AMS behaviour. It characterizes the current
implementation; it does not impose new behaviour. Where the current behaviour
is a quirk or limitation, the test is named "(limitation)" and records it as it
is; that is NOT an endorsement and nothing here should be "fixed" by this
phase.

Run it against UNMODIFIED application code first (Checkpoint A), and again
after every later checkpoint: every test must pass unchanged, except where an
approved, explicitly documented SAP change intentionally alters a case (the
only intended such change is that ordinary AMS login/refresh will refuse SAP
admins / SAP-scoped sessions, which no existing account or token is).

Modelled on the repository's other standalone HTTP-level scripts: the real
FastAPI app through `httpx.ASGITransport`, real endpoints and real JWTs, a
`_Results` tracker, a `zztest_authchar_` prefix on every created row, and
cleanup in `finally`. Runs against the local development database configured
in `.env` (`DATABASE_URL`), never production. No email is sent by any
endpoint exercised here.

Timing note: the refresh JWT used to contain only `sub`, `type` and `exp` (whole
seconds), so two refresh tokens issued to the same user in the same second were
byte-identical and collided on the unique `token_hash` (a 500 on rapid refresh).
Refresh tokens now carry a unique `jti` (see `t_refresh_token_same_second_distinct`);
the flows below still space most issuance by more than one second, which is harmless.

Run with:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_auth_characterization
"""
import asyncio
import hashlib
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from jose import jwt as jose_jwt
from sqlalchemy import delete, func, select, text, update

from app.core.config import settings
from app.core.security import create_access_token, create_refresh_token, hash_password, verify_password
from app.db.base import AsyncSessionLocal
from app.main import app
from app.models.user import Department, RefreshToken, User, UserRole, UserRoleAssignment

_TAG = uuid.uuid4().hex[:6]
_PFX = "zztest_authchar_"
_UA = "ZZTEST-authchar"
_PW = "ZZTestPassw0rd1"
_PW2 = "ZZTestChanged0042"
_MIN_GAP = 1.15  # seconds between token issuance for the same user (see module docstring)


class _Skip(Exception):
    """Raised by a test that cannot run because of a documented, pre-existing defect."""


class _Results:
    def __init__(self):
        self.passed: list[str] = []
        self.failed: list[tuple[str, str]] = []
        self.skipped: list[tuple[str, str]] = []
        self.notes: list[str] = []

    def record(self, name: str, ok: bool, detail: str = "") -> None:
        (self.passed if ok else self.failed).append(name if ok else (name, detail))
        print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))

    def skip(self, name: str, why: str) -> None:
        self.skipped.append((name, why))
        print(f"SKIP: {name} — {why}")


RESULTS = _Results()
U: dict[str, uuid.UUID] = {}
A: dict[str, dict[str, uuid.UUID]] = {}     # key -> role-name -> assignment id
S: dict = {}
_LAST_ISSUE: dict[str, float] = {}


def _email(key: str) -> str:
    return f"{_PFX}{key}_{_TAG}@avfu.ac.in"


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _call(method: str, url: str, token=None, **kw) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    headers["User-Agent"] = _UA
    async with _client() as c:
        return await c.request(method, f"/api/v1{url}", headers=headers, **kw)


async def _space(key: str) -> None:
    """Never issue two tokens to the same user within the same second."""
    last = _LAST_ISSUE.get(key)
    if last is not None:
        wait = _MIN_GAP - (time.monotonic() - last)
        if wait > 0:
            await asyncio.sleep(wait)
    _LAST_ISSUE[key] = time.monotonic()


async def _login(key: str, password: str = _PW, email: str | None = None) -> httpx.Response:
    await _space(key)
    try:
        return await _call("POST", "/auth/login", None, json={"email": email or _email(key), "password": password})
    finally:
        _LAST_ISSUE[key] = time.monotonic()   # measured from when the token was ISSUED (call return), not when the call began


async def _refresh(key: str, refresh_token: str) -> httpx.Response:
    await _space(key)
    try:
        return await _call("POST", "/auth/refresh", None, json={"refresh_token": refresh_token})
    finally:
        _LAST_ISSUE[key] = time.monotonic()


def _claims(token: str) -> dict:
    return jose_jwt.get_unverified_claims(token)


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def _row_by_id(sid) -> RefreshToken | None:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(RefreshToken).where(RefreshToken.id == uuid.UUID(str(sid))))).scalar_one_or_none()


async def _row_by_hash(token: str) -> RefreshToken | None:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(RefreshToken).where(RefreshToken.token_hash == _sha(token)))).scalar_one_or_none()


async def _session_count(key: str) -> int:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(RefreshToken).where(RefreshToken.user_id == U[key]))).scalar_one()


async def _db_user(key: str) -> User:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(User).where(User.id == U[key]))).scalar_one()


async def _mk_user(key: str, role: UserRole, dept=None, *, password: str | None = _PW, active: bool = True,
                   extra_roles: tuple[UserRole, ...] = (), with_assignment: bool = True) -> None:
    async with AsyncSessionLocal() as db:
        u = User(
            email=_email(key), first_name="ZZTEST", last_name=f"AUTHCHAR{key}", role=role,
            department_id=dept.id if dept else None, is_active=active, is_verified=True,
            hashed_password=hash_password(password) if password else None, must_change_password=False,
        )
        db.add(u)
        await db.flush()
        A[key] = {}
        if with_assignment:
            for r in (role, *extra_roles):
                a = UserRoleAssignment(user_id=u.id, role=r, department_id=dept.id if dept and r in (UserRole.HOD, UserRole.FACULTY) else None)
                db.add(a)
                await db.flush()
                A[key][r.value] = a.id
        U[key] = u.id
        await db.commit()


async def _setup() -> None:
    async with AsyncSessionLocal() as db:
        S["D1"] = (await db.execute(select(Department).order_by(Department.code).limit(1))).scalar_one()
    d = S["D1"]
    await _mk_user("plain", UserRole.FACULTY, d)
    await _mk_user("multi", UserRole.FACULTY, d, extra_roles=(UserRole.STUDENT,))   # FACULTY@dept + STUDENT
    await _mk_user("other", UserRole.FACULTY, d)
    await _mk_user("inactive", UserRole.FACULTY, d, active=False)
    await _mk_user("nohash", UserRole.FACULTY, d, password=None)
    await _mk_user("legacy", UserRole.STUDENT, None, with_assignment=False)
    for k in ("rf", "lo", "pw", "sw", "claims"):
        await _mk_user(k, UserRole.FACULTY, d)
    # Legacy primary role STUDENT with an additional FACULTY@dept assignment (the default role follows the legacy role).
    await _mk_user("rfm", UserRole.STUDENT, d, extra_roles=(UserRole.FACULTY,))
    await _mk_user("swm", UserRole.STUDENT, d, extra_roles=(UserRole.FACULTY,))
    await _probe_refresh()


async def _probe_refresh() -> None:
    """Pre-existing defect (commit 496de9a, 2026-09-17): `POST /auth/refresh` calls `verify_token`, which is
    no longer imported in auth.py, so every call raises NameError (HTTP 500). Detect which state we are in so
    the refresh-dependent assertions run automatically once that defect is fixed."""
    S["refresh_broken"] = False
    try:
        r = await _call("POST", "/auth/refresh", None, json={"refresh_token": "garbage"})
        S["refresh_probe"] = f"HTTP {r.status_code}"
    except NameError as e:
        S["refresh_broken"] = True
        S["refresh_probe"] = f"NameError: {e}"
    print(f"refresh probe: {S['refresh_probe']}  (refresh_broken={S['refresh_broken']})")


def _need_refresh(why: str = "") -> None:
    if S.get("refresh_broken"):
        raise _Skip("blocked by the pre-existing defect: POST /auth/refresh raises NameError('verify_token') on every call" + (f" ({why})" if why else ""))


def _refresh_note(what: str) -> None:
    if S.get("refresh_broken"):
        RESULTS.notes.append(f"not exercised (refresh broken): {what}")


async def _teardown() -> None:
    async with AsyncSessionLocal() as db:
        ids = (await db.execute(select(User.id).where(User.email.like(f"{_PFX}%")))).scalars().all()
        if ids:
            await db.execute(delete(RefreshToken).where(RefreshToken.user_id.in_(ids)))
            await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(ids)))
        await db.execute(delete(User).where(User.email.like(f"{_PFX}%")))
        await db.commit()


async def _run(name, fn):
    try:
        await fn()
        RESULTS.record(name, True)
    except _Skip as e:
        RESULTS.skip(name, str(e))
    except Exception as e:  # noqa: BLE001
        RESULTS.record(name, False, f"{type(e).__name__}: {e}")


# ═══ 1. LOGIN ═══════════════════════════════════════════════════════════════

async def t_login_valid_shape_and_session_row():
    r = await _login("plain")
    assert r.status_code == 200, r.text
    b = r.json()
    assert set(b.keys()) == {"access_token", "refresh_token", "token_type", "user"}, sorted(b.keys())
    assert b["token_type"] == "bearer"
    u = b["user"]
    for k in ("id", "email", "role", "assigned_roles", "active_role", "assigned_role_assignments", "active_role_assignment_id", "must_change_password"):
        assert k in u, f"user dict is missing {k!r}"
    assert u["email"] == _email("plain") and u["id"] == str(U["plain"]) and u["active_role"] == "faculty"
    # Access token claims: exactly sub/type/sid/exp — no role, no scope.
    ac = _claims(b["access_token"])
    assert set(ac.keys()) == {"sub", "type", "sid", "exp"}, sorted(ac.keys())
    assert ac["type"] == "access" and ac["sub"] == str(U["plain"])
    # Refresh token claims: exactly sub/type/exp.
    rc = _claims(b["refresh_token"])
    assert set(rc.keys()) == {"sub", "type", "jti", "exp"}, sorted(rc.keys())
    assert rc["type"] == "refresh" and rc["sub"] == str(U["plain"])
    # The session row.
    row = await _row_by_id(ac["sid"])
    assert row is not None and row.user_id == U["plain"] and row.is_revoked is False
    assert row.token_hash == _sha(b["refresh_token"]), "stored hash is sha256 of the refresh token"
    assert row.device_info == _UA, "device_info is the request User-Agent"
    assert row.active_role_assignment_id == A["plain"]["faculty"]
    assert str(row.active_role_assignment_id) == u["active_role_assignment_id"]
    S["plain_login"] = b


async def t_login_email_is_case_insensitive():
    r = await _login("plain", email=_email("plain").upper())
    assert r.status_code == 200, r.text
    assert r.json()["user"]["id"] == str(U["plain"])


async def t_login_wrong_password_is_401_and_creates_no_session():
    before = await _session_count("other")
    r = await _login("other", password="definitely-wrong")
    assert r.status_code == 401 and r.json()["detail"] == "Incorrect email or password.", (r.status_code, r.text)
    assert await _session_count("other") == before


async def t_login_unknown_email_is_the_same_401():
    r = await _call("POST", "/auth/login", None, json={"email": f"{_PFX}nobody_{_TAG}@avfu.ac.in", "password": _PW})
    assert r.status_code == 401 and r.json()["detail"] == "Incorrect email or password.", (r.status_code, r.text)


async def t_login_account_without_password_hash_is_401():
    r = await _login("nohash")
    assert r.status_code == 401 and r.json()["detail"] == "Incorrect email or password.", (r.status_code, r.text)


async def t_login_inactive_account_is_403_only_after_correct_password():
    before = await _session_count("inactive")
    r = await _login("inactive")
    assert r.status_code == 403 and r.json()["detail"] == "Account deactivated.", (r.status_code, r.text)
    r2 = await _login("inactive", password="wrong-password")
    assert r2.status_code == 401 and r2.json()["detail"] == "Incorrect email or password.", "password is checked BEFORE the active flag"
    assert await _session_count("inactive") == before, "a refused login creates no session"


async def t_login_invalid_payload_is_422():
    for body in ({"email": _email("plain")}, {"password": _PW}, {"email": "not-an-email", "password": _PW}):
        r = await _call("POST", "/auth/login", None, json=body)
        assert r.status_code == 422, (body, r.status_code, r.text)


async def t_login_multi_role_default_follows_the_legacy_role_and_pins_that_assignment():
    """The default active role is the assignment matching the account's legacy `User.role` (the privilege-ordered
    list is only the fallback when no assignment matches it)."""
    for key, legacy, expected_active in (("multi", "faculty", "faculty"), ("swm", "student", "student")):
        r = await _login(key)
        assert r.status_code == 200, r.text
        u = r.json()["user"]
        assert sorted(u["assigned_roles"]) == ["faculty", "student"], (key, u["assigned_roles"])
        assert u["role"] == legacy and u["active_role"] == expected_active, (key, u["role"], u["active_role"])
        assert u["active_role_assignment_id"] == str(A[key][expected_active])
        row = await _row_by_id(_claims(r.json()["access_token"])["sid"])
        assert row.active_role_assignment_id == A[key][expected_active]


async def t_login_account_with_no_assignment_row_self_heals_from_legacy_role():
    async with AsyncSessionLocal() as db:
        n = (await db.execute(select(func.count()).select_from(UserRoleAssignment).where(UserRoleAssignment.user_id == U["legacy"]))).scalar_one()
    assert n == 0, "precondition: no assignment rows"
    r = await _login("legacy")
    assert r.status_code == 200, r.text
    assert r.json()["user"]["active_role"] == "student"
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(UserRoleAssignment).where(UserRoleAssignment.user_id == U["legacy"]))).scalars().all()
    assert len(rows) == 1 and rows[0].role == UserRole.STUDENT and rows[0].department_id is None, "login persists one assignment equal to the legacy role"


async def t_two_logins_create_two_independent_sessions():
    a = await _login("plain")
    b = await _login("plain")
    assert a.status_code == 200 and b.status_code == 200
    ca, cb = _claims(a.json()["access_token"]), _claims(b.json()["access_token"])
    assert ca["sid"] != cb["sid"]
    assert a.json()["refresh_token"] != b.json()["refresh_token"]
    assert (await _row_by_id(ca["sid"])).is_revoked is False and (await _row_by_id(cb["sid"])).is_revoked is False


async def t_refresh_token_same_second_distinct():
    """(regression) Refresh tokens carry a unique `jti`, so the same user's tokens issued within one
    second are distinct. Previously they were byte-identical and, `token_hash` being UNIQUE, a login or
    refresh in the same second as another issuance failed with a 500 (signing the user out). Verified at
    the token level and end to end: back-to-back logins and refreshes with NO spacing all succeed and
    every refresh-token rotation yields a new, working, single-use token."""
    sub = str(uuid.uuid4())
    for _ in range(50):
        t1 = create_refresh_token(sub)
        t2 = create_refresh_token(sub)
        if _claims(t1)["exp"] == _claims(t2)["exp"]:
            assert t1 != t2, "same-second refresh tokens for one subject must differ"
            assert _claims(t1)["jti"] != _claims(t2)["jti"]
            break
    else:
        raise AssertionError("could not obtain two tokens within one second")
    async with AsyncSessionLocal() as db:
        idx = (await db.execute(text(
            "select indexdef from pg_indexes where tablename='ams_refresh_tokens' and indexdef like '%UNIQUE%' and indexdef like '%token_hash%'"
        ))).scalars().all()
    assert idx, "a unique index on ams_refresh_tokens.token_hash still exists"
    # end to end, deliberately NOT spaced
    await _space("rf")
    a = await _call("POST", "/auth/login", None, json={"email": _email("rf"), "password": _PW})
    b = await _call("POST", "/auth/login", None, json={"email": _email("rf"), "password": _PW})
    assert a.status_code == 200 and b.status_code == 200, (a.status_code, b.status_code, b.text[:200])
    assert a.json()["refresh_token"] != b.json()["refresh_token"]
    tok = b.json()["refresh_token"]
    seen = {a.json()["refresh_token"], tok}
    for i in range(4):  # consecutive rotations, no pauses
        r = await _call("POST", "/auth/refresh", None, json={"refresh_token": tok})
        assert r.status_code == 200, (i, r.status_code, r.text[:200])
        nxt = r.json()["refresh_token"]
        assert nxt not in seen, "every rotation yields a brand-new refresh token"
        old = await _call("POST", "/auth/refresh", None, json={"refresh_token": tok})
        assert old.status_code == 401, "the rotated-out token is single use"
        seen.add(nxt)
        tok = nxt
    _LAST_ISSUE["rf"] = time.monotonic()


# ═══ 2. ACCESS-TOKEN RESOLUTION (get_current_user), exercised via GET /auth/me ═

async def t_no_credentials_is_rejected_with_403_not_authenticated():
    r = await _call("GET", "/auth/me", None)
    assert r.status_code == 403 and r.json()["detail"] == "Not authenticated", (r.status_code, r.text)


async def t_bad_tokens_are_401():
    for tok, why in (("garbage", "garbage"), (S["plain_login"]["refresh_token"], "a refresh token presented as an access token")):
        r = await _call("GET", "/auth/me", tok)
        assert r.status_code == 401 and r.json()["detail"] == "Invalid token.", (why, r.status_code, r.text)
    expired = jose_jwt.encode(
        {"sub": str(U["plain"]), "type": "access", "exp": datetime.now(timezone.utc) - timedelta(minutes=5)},
        settings.SECRET_KEY, algorithm="HS256")
    r = await _call("GET", "/auth/me", expired)
    assert r.status_code == 401 and r.json()["detail"] == "Invalid token.", (r.status_code, r.text)
    wrong_key = jose_jwt.encode(
        {"sub": str(U["plain"]), "type": "access", "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
        "not-the-secret-key-" + _TAG, algorithm="HS256")
    r = await _call("GET", "/auth/me", wrong_key)
    assert r.status_code == 401, (r.status_code, r.text)


async def t_token_for_unknown_or_inactive_user_is_401_user_not_found():
    for sub, why in ((str(uuid.uuid4()), "nonexistent user"), (str(U["inactive"]), "inactive user")):
        r = await _call("GET", "/auth/me", create_access_token(sub))
        assert r.status_code == 401 and r.json()["detail"] == "User not found.", (why, r.status_code, r.text)


async def t_token_without_sid_still_authenticates_with_the_default_role():
    r = await _call("GET", "/auth/me", create_access_token(str(U["multi"])))
    assert r.status_code == 200, r.text
    assert r.json()["active_role"] == "faculty", "no session -> the deterministic default, i.e. the assignment matching the legacy role (FACULTY)"


async def t_unknown_or_foreign_sid_is_ignored_not_rejected():
    r = await _call("GET", "/auth/me", create_access_token(str(U["plain"]), {"sid": str(uuid.uuid4())}))
    assert r.status_code == 200, r.text
    # A sid belonging to ANOTHER user's session is ignored too (session lookup also filters on user_id).
    other = await _login("other")
    other_sid = _claims(other.json()["access_token"])["sid"]
    r = await _call("GET", "/auth/me", create_access_token(str(U["plain"]), {"sid": other_sid}))
    assert r.status_code == 200 and r.json()["id"] == str(U["plain"]), r.text
    assert (await _row_by_id(other_sid)).user_id == U["other"], "the other user's session row is untouched"


async def t_me_matches_the_login_user_dict_for_the_active_session():
    me = await _call("GET", "/auth/me", S["plain_login"]["access_token"])
    assert me.status_code == 200, me.text
    for k in ("id", "email", "active_role", "active_role_assignment_id", "assigned_roles", "must_change_password"):
        assert me.json()[k] == S["plain_login"]["user"][k], k


# ═══ 3. REFRESH ═════════════════════════════════════════════════════════════

async def t_refresh_endpoint_current_state_known_defect():
    """(known defect, pre-existing) While the defect exists, EVERY call to POST /auth/refresh raises
    NameError (HTTP 500) — valid token, garbage or an access token alike — and a failed call has no side
    effect (no session row created or revoked). Once the defect is fixed this test passes through its
    'working' branch (the detailed rotation behaviour is then asserted by the tests that follow)."""
    if not S["refresh_broken"]:
        return
    login = (await _login("rf")).json()
    row_before = await _row_by_hash(login["refresh_token"])
    count_before = await _session_count("rf")
    for tok, why in ((login["refresh_token"], "a valid refresh token"), (login["access_token"], "an access token"), ("garbage", "garbage")):
        await _space("rf")
        try:
            r = await _call("POST", "/auth/refresh", None, json={"refresh_token": tok})
        except NameError as e:
            assert "verify_token" in str(e), str(e)
        else:
            raise AssertionError(f"{why}: expected the NameError defect, got HTTP {r.status_code}")
    assert await _session_count("rf") == count_before, "a crashed refresh creates no session row"
    assert (await _row_by_hash(login["refresh_token"])).is_revoked is False and row_before.is_revoked is False, "...and revokes nothing"


async def t_refresh_rotates_and_revokes_the_old_session_row():
    _need_refresh()
    login = await _login("rf")
    old = login.json()
    r = await _refresh("rf", old["refresh_token"])
    assert r.status_code == 200, r.text
    new = r.json()
    assert set(new.keys()) == {"access_token", "refresh_token", "token_type", "user"}
    assert new["access_token"] != old["access_token"] and new["refresh_token"] != old["refresh_token"]
    old_sid, new_sid = _claims(old["access_token"])["sid"], _claims(new["access_token"])["sid"]
    assert old_sid != new_sid
    assert (await _row_by_id(old_sid)).is_revoked is True, "the presented refresh token's row is revoked"
    nr = await _row_by_id(new_sid)
    assert nr.is_revoked is False and nr.token_hash == _sha(new["refresh_token"]) and nr.user_id == U["rf"]
    assert (await _call("GET", "/auth/me", new["access_token"])).status_code == 200
    S["rf_old"], S["rf_new"] = old, new


async def t_refresh_reusing_the_old_token_is_401_revoked():
    _need_refresh()
    r = await _call("POST", "/auth/refresh", None, json={"refresh_token": S["rf_old"]["refresh_token"]})
    assert r.status_code == 401 and r.json()["detail"] == "Refresh token revoked.", (r.status_code, r.text)


async def t_refresh_old_access_token_keeps_working_after_rotation():
    _need_refresh()
    r = await _call("GET", "/auth/me", S["rf_old"]["access_token"])
    assert r.status_code == 200, "rotation revokes the refresh row but does not invalidate the previously issued access token"
    # ...and it now resolves with NO live session (falls back to the default role).
    assert r.json()["active_role"] == "faculty"


async def t_refresh_rejects_non_refresh_garbage_and_unstored_tokens():
    _need_refresh()
    await _space("rf")   # the "never stored" token below must not be byte-identical to one issued in the same second
    for tok, why, detail in (
        (S["rf_new"]["access_token"], "an access token", "Invalid refresh token."),
        ("garbage", "garbage", "Invalid refresh token."),
        (create_refresh_token(str(U["rf"])), "a validly signed token that was never stored", "Refresh token revoked."),
    ):
        r = await _call("POST", "/auth/refresh", None, json={"refresh_token": tok})
        assert r.status_code == 401 and r.json()["detail"] == detail, (why, r.status_code, r.text)


async def t_refresh_for_inactive_user_is_401_user_not_found_and_does_not_persist_the_revocation():
    _need_refresh()
    uid = U["rf"]
    login = await _login("rf")
    tok = login.json()["refresh_token"]
    async with AsyncSessionLocal() as db:
        await db.execute(update(User).where(User.id == uid).values(is_active=False))
        await db.commit()
    try:
        await _space("rf")
        r = await _call("POST", "/auth/refresh", None, json={"refresh_token": tok})
        assert r.status_code == 401 and r.json()["detail"] == "User not found.", (r.status_code, r.text)
        row = await _row_by_hash(tok)
        assert row.is_revoked is False, "the early 401 never commits the revocation (the row stays usable once the account is reactivated)"
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(update(User).where(User.id == uid).values(is_active=True))
            await db.commit()


async def t_refresh_recomputes_the_default_role_and_ignores_a_switched_one():
    _need_refresh()
    login = await _login("rfm")
    tok, acc = login.json()["refresh_token"], login.json()["access_token"]
    assert login.json()["user"]["active_role"] == "student"
    sw = await _call("POST", "/auth/switch-role", acc, json={"assignment_id": str(A["rfm"]["faculty"])})
    assert sw.status_code == 200 and sw.json()["active_role"] == "faculty", sw.text
    r = await _refresh("rfm", tok)
    assert r.status_code == 200, r.text
    assert r.json()["user"]["active_role"] == "student", "a refresh starts a NEW session at the default role; the switch is not carried over"


# ═══ 4. LOGOUT ══════════════════════════════════════════════════════════════

async def t_logout_revokes_the_refresh_token_row():
    login = (await _login("lo")).json()
    r = await _call("POST", "/auth/logout", login["access_token"], json={"refresh_token": login["refresh_token"]})
    assert r.status_code == 200 and r.json() == {"message": "Signed out."}, (r.status_code, r.text)
    assert (await _row_by_hash(login["refresh_token"])).is_revoked is True
    if not S["refresh_broken"]:
        rr = await _call("POST", "/auth/refresh", None, json={"refresh_token": login["refresh_token"]})
        assert rr.status_code == 401 and rr.json()["detail"] == "Refresh token revoked."
    else:
        _refresh_note("refreshing with the logged-out refresh token -> 401 'Refresh token revoked.'")
    S["lo"] = login


async def t_logout_access_token_still_authenticates_afterwards_limitation():
    """(limitation) Logout revokes only the refresh token row. The access token it was issued with
    keeps authenticating until it expires: `get_current_user` treats a revoked session as 'no session'
    and falls back to the default role instead of rejecting."""
    r = await _call("GET", "/auth/me", S["lo"]["access_token"])
    assert r.status_code == 200 and r.json()["id"] == str(U["lo"]), (r.status_code, r.text)


async def t_logout_session_no_longer_supports_role_switching():
    r = await _call("POST", "/auth/switch-role", S["lo"]["access_token"], json={"assignment_id": str(A["lo"]["faculty"])})
    assert r.status_code == 401 and "does not support role switching" in r.json()["detail"], (r.status_code, r.text)


async def t_logout_with_unknown_refresh_token_is_200_and_revokes_nothing():
    login = (await _login("lo")).json()
    r = await _call("POST", "/auth/logout", login["access_token"], json={"refresh_token": "not-a-real-token"})
    assert r.status_code == 200 and r.json() == {"message": "Signed out."}
    assert (await _row_by_hash(login["refresh_token"])).is_revoked is False
    S["lo2"] = login


async def t_logout_requires_an_access_token():
    r = await _call("POST", "/auth/logout", None, json={"refresh_token": S["lo2"]["refresh_token"]})
    assert r.status_code == 403 and r.json()["detail"] == "Not authenticated", (r.status_code, r.text)
    assert (await _row_by_hash(S["lo2"]["refresh_token"])).is_revoked is False


async def t_logout_does_not_check_refresh_token_ownership_limitation():
    """(limitation) The revoked row is found by token hash alone; it is not required to belong to the
    caller. (Exploiting it needs the other session's raw refresh token.)"""
    victim = (await _login("other")).json()
    me = (await _login("lo")).json()
    r = await _call("POST", "/auth/logout", me["access_token"], json={"refresh_token": victim["refresh_token"]})
    assert r.status_code == 200, r.text
    assert (await _row_by_hash(victim["refresh_token"])).is_revoked is True
    assert (await _row_by_hash(me["refresh_token"])).is_revoked is False


async def t_logging_out_one_session_leaves_the_users_other_session_usable():
    s1 = (await _login("lo")).json()
    s2 = (await _login("lo")).json()
    await _call("POST", "/auth/logout", s1["access_token"], json={"refresh_token": s1["refresh_token"]})
    assert (await _row_by_hash(s1["refresh_token"])).is_revoked is True
    assert (await _row_by_hash(s2["refresh_token"])).is_revoked is False, "the other session's row is untouched"
    assert (await _call("GET", "/auth/me", s2["access_token"])).status_code == 200
    if not S["refresh_broken"]:
        r = await _refresh("lo", s2["refresh_token"])
        assert r.status_code == 200, r.text
    else:
        _refresh_note("rotating the surviving session's refresh token -> 200")


# ═══ 5. PASSWORD CHANGE ═════════════════════════════════════════════════════

async def t_change_password_updates_hash_clears_flag_and_needs_no_old_password():
    async with AsyncSessionLocal() as db:
        await db.execute(update(User).where(User.id == U["pw"]).values(must_change_password=True))
        await db.commit()
    S["pw_other_session"] = (await _login("pw")).json()   # a second session opened BEFORE the change
    s = (await _login("pw")).json()
    assert s["user"]["must_change_password"] is True
    S["pw_session"] = s
    r = await _call("POST", "/auth/change-password", s["access_token"], json={"new_password": _PW2, "confirm_password": _PW2})
    assert r.status_code == 200 and r.json() == {"message": "Password changed."}, (r.status_code, r.text)
    u = await _db_user("pw")
    assert u.must_change_password is False
    assert verify_password(_PW2, u.hashed_password) and not verify_password(_PW, u.hashed_password)
    assert _PW2 not in r.text


async def t_change_password_old_password_stops_working_new_one_works():
    old = await _login("pw", password=_PW)
    assert old.status_code == 401 and old.json()["detail"] == "Incorrect email or password.", old.text
    new = await _login("pw", password=_PW2)
    assert new.status_code == 200 and new.json()["user"]["must_change_password"] is False, new.text


async def t_change_password_does_not_revoke_existing_sessions_limitation():
    """The session that changed the password continues; every OTHER session of the account is logged out
    (BUSINESS_LOGIC.md AU.6 — this used to be a known limitation)."""
    other = await _row_by_hash(S["pw_other_session"]["refresh_token"])
    assert other.is_revoked is True, "a session opened before the change is revoked"
    s = S["pw_session"]
    assert (await _call("GET", "/auth/me", s["access_token"])).status_code == 200
    row = await _row_by_hash(s["refresh_token"])
    assert row.is_revoked is False
    if not S["refresh_broken"]:
        r = await _refresh("pw", s["refresh_token"])
        assert r.status_code == 200, r.text
    else:
        _refresh_note("rotating the pre-change refresh token after a password change -> 200")


async def t_change_password_validation_and_auth():
    s = (await _login("pw", password=_PW2)).json()
    before = (await _db_user("pw")).hashed_password
    for body, why in (
        ({"new_password": "short1", "confirm_password": "short1"}, "under 8 characters"),
        ({"new_password": "onlyletters", "confirm_password": "onlyletters"}, "no digit"),
        ({"new_password": "123456789", "confirm_password": "123456789"}, "no letter"),
        ({"new_password": "LongEnough123", "confirm_password": "Different123"}, "mismatch"),
        ({"new_password": "LongEnough123"}, "missing confirm"),
    ):
        r = await _call("POST", "/auth/change-password", s["access_token"], json=body)
        assert r.status_code == 422, (why, r.status_code, r.text)
    r = await _call("POST", "/auth/change-password", s["access_token"], json={"new_password": _PW2, "confirm_password": _PW2})
    assert r.status_code == 400 and "different" in r.text, ("same as the current password", r.status_code, r.text)
    r = await _call("POST", "/auth/change-password", None, json={"new_password": "LongEnough123", "confirm_password": "LongEnough123"})
    assert r.status_code == 403, (r.status_code, r.text)
    assert (await _db_user("pw")).hashed_password == before, "rejected requests change nothing"


# ═══ 6. ROLE SWITCHING ══════════════════════════════════════════════════════

async def t_switch_role_to_own_assignment_updates_the_session_and_returns_the_user():
    s = (await _login("swm")).json()
    S["swm"] = s
    assert s["user"]["active_role"] == "student"
    r = await _call("POST", "/auth/switch-role", s["access_token"], json={"assignment_id": str(A["swm"]["faculty"])})
    assert r.status_code == 200, r.text
    u = r.json()
    assert u["active_role"] == "faculty" and u["active_role_assignment_id"] == str(A["swm"]["faculty"])
    assert u["active_department_id"] == str(S["D1"].id)
    sid = _claims(s["access_token"])["sid"]
    assert (await _row_by_id(sid)).active_role_assignment_id == A["swm"]["faculty"]
    # The SAME access token now resolves to the new active role — no new token is issued.
    me = await _call("GET", "/auth/me", s["access_token"])
    assert me.json()["active_role"] == "faculty"
    assert set(u.keys()) == set(s["user"].keys()), "switch-role returns the same user-dict shape as login"


async def t_switch_role_is_per_session_other_sessions_are_unaffected():
    other_session = (await _login("swm")).json()
    assert other_session["user"]["active_role"] == "student", "a fresh login of the same user starts at the default"
    assert (await _call("GET", "/auth/me", S["swm"]["access_token"])).json()["active_role"] == "faculty"
    assert (await _call("GET", "/auth/me", other_session["access_token"])).json()["active_role"] == "student"


async def t_switch_role_back_and_to_the_current_assignment_is_allowed():
    acc = S["swm"]["access_token"]
    r = await _call("POST", "/auth/switch-role", acc, json={"assignment_id": str(A["swm"]["student"])})
    assert r.status_code == 200 and r.json()["active_role"] == "student", r.text
    r = await _call("POST", "/auth/switch-role", acc, json={"assignment_id": str(A["swm"]["student"])})
    assert r.status_code == 200 and r.json()["active_role"] == "student", "switching to the already-active assignment is a no-op success"


async def t_switch_role_rejects_foreign_or_unknown_assignment_ids_and_changes_nothing():
    acc = S["swm"]["access_token"]
    sid = _claims(acc)["sid"]
    before = (await _row_by_id(sid)).active_role_assignment_id
    for aid, why in ((A["other"]["faculty"], "another user's assignment"), (uuid.uuid4(), "a random id")):
        r = await _call("POST", "/auth/switch-role", acc, json={"assignment_id": str(aid)})
        assert r.status_code == 403 and r.json()["detail"] == "This role/department assignment does not belong to your account.", (why, r.status_code, r.text)
    assert (await _row_by_id(sid)).active_role_assignment_id == before


async def t_switch_role_needs_a_live_identifiable_session():
    no_sid = create_access_token(str(U["swm"]))
    r = await _call("POST", "/auth/switch-role", no_sid, json={"assignment_id": str(A["swm"]["faculty"])})
    assert r.status_code == 401 and "does not support role switching" in r.json()["detail"], (r.status_code, r.text)
    r = await _call("POST", "/auth/switch-role", None, json={"assignment_id": str(A["swm"]["faculty"])})
    assert r.status_code == 403, (r.status_code, r.text)
    r = await _call("POST", "/auth/switch-role", S["swm"]["access_token"], json={"assignment_id": "not-a-uuid"})
    assert r.status_code == 422, (r.status_code, r.text)


# ═══ runner ═════════════════════════════════════════════════════════════════

TESTS = [
    ("login: valid credentials -> token/claim/session-row shape", t_login_valid_shape_and_session_row),
    ("login: email is case-insensitive", t_login_email_is_case_insensitive),
    ("login: wrong password -> 401 and no session row", t_login_wrong_password_is_401_and_creates_no_session),
    ("login: unknown email -> the same 401", t_login_unknown_email_is_the_same_401),
    ("login: account with no password hash -> 401", t_login_account_without_password_hash_is_401),
    ("login: inactive account -> 403 only after a correct password", t_login_inactive_account_is_403_only_after_correct_password),
    ("login: invalid payload -> 422", t_login_invalid_payload_is_422),
    ("login: multi-role default follows the legacy role and pins that assignment", t_login_multi_role_default_follows_the_legacy_role_and_pins_that_assignment),
    ("login: account with no assignment row self-heals from the legacy role", t_login_account_with_no_assignment_row_self_heals_from_legacy_role),
    ("login: two logins -> two independent sessions", t_two_logins_create_two_independent_sessions),
    ("refresh token same-second issuance is distinct (jti regression)", t_refresh_token_same_second_distinct),
    ("token: no credentials -> 403 Not authenticated", t_no_credentials_is_rejected_with_403_not_authenticated),
    ("token: garbage / refresh-as-access / expired / wrong-key -> 401", t_bad_tokens_are_401),
    ("token: unknown or inactive user -> 401 User not found", t_token_for_unknown_or_inactive_user_is_401_user_not_found),
    ("token: no sid claim still authenticates (default role)", t_token_without_sid_still_authenticates_with_the_default_role),
    ("token: unknown or foreign sid is ignored, not rejected", t_unknown_or_foreign_sid_is_ignored_not_rejected),
    ("token: /auth/me matches the login user dict", t_me_matches_the_login_user_dict_for_the_active_session),
    ("refresh: current state — known defect (NameError) or, once fixed, working", t_refresh_endpoint_current_state_known_defect),
    ("refresh: rotation revokes the old row and issues a new session", t_refresh_rotates_and_revokes_the_old_session_row),
    ("refresh: reusing the old refresh token -> 401 revoked", t_refresh_reusing_the_old_token_is_401_revoked),
    ("refresh: the old access token keeps working after rotation", t_refresh_old_access_token_keeps_working_after_rotation),
    ("refresh: access-token/garbage/unstored tokens -> 401", t_refresh_rejects_non_refresh_garbage_and_unstored_tokens),
    ("refresh: inactive user -> 401 and the revocation is not persisted", t_refresh_for_inactive_user_is_401_user_not_found_and_does_not_persist_the_revocation),
    ("refresh: recomputes the default role, ignores a switched role", t_refresh_recomputes_the_default_role_and_ignores_a_switched_one),
    ("logout: revokes the refresh token row", t_logout_revokes_the_refresh_token_row),
    ("logout: the access token still authenticates afterwards (limitation)", t_logout_access_token_still_authenticates_afterwards_limitation),
    ("logout: the logged-out session no longer supports role switching", t_logout_session_no_longer_supports_role_switching),
    ("logout: unknown refresh token -> 200, nothing revoked", t_logout_with_unknown_refresh_token_is_200_and_revokes_nothing),
    ("logout: requires an access token", t_logout_requires_an_access_token),
    ("logout: refresh-token ownership is not checked (limitation)", t_logout_does_not_check_refresh_token_ownership_limitation),
    ("logout: one session's logout leaves the user's other session usable", t_logging_out_one_session_leaves_the_users_other_session_usable),
    ("change-password: updates hash, clears flag, no old password needed", t_change_password_updates_hash_clears_flag_and_needs_no_old_password),
    ("change-password: old password stops working, new one works", t_change_password_old_password_stops_working_new_one_works),
    ("change-password: the current session continues, other sessions are revoked", t_change_password_does_not_revoke_existing_sessions_limitation),
    ("change-password: validation and authentication", t_change_password_validation_and_auth),
    ("switch-role: own assignment updates the session and returns the user", t_switch_role_to_own_assignment_updates_the_session_and_returns_the_user),
    ("switch-role: per-session, other sessions unaffected", t_switch_role_is_per_session_other_sessions_are_unaffected),
    ("switch-role: switching back / to the current assignment is allowed", t_switch_role_back_and_to_the_current_assignment_is_allowed),
    ("switch-role: foreign or unknown assignment id -> 403, nothing changes", t_switch_role_rejects_foreign_or_unknown_assignment_ids_and_changes_nothing),
    ("switch-role: needs a live identifiable session", t_switch_role_needs_a_live_identifiable_session),
]


async def main() -> int:
    print(f"Auth characterization — tag {_TAG}")
    try:
        await _setup()
        for name, fn in TESTS:
            await _run(name, fn)
    finally:
        await _teardown()
        async with AsyncSessionLocal() as db:
            left = (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"{_PFX}%")))).scalar_one()
        print(f"cleanup: {left} leftover zztest_authchar_ users")
    print(f"\n{len(RESULTS.passed)} passed, {len(RESULTS.failed)} failed, {len(RESULTS.skipped)} skipped")
    for n, d in RESULTS.failed:
        print(f"  FAILED: {n} — {d}")
    for n, d in RESULTS.skipped:
        print(f"  SKIPPED: {n} — {d}")
    for note in RESULTS.notes:
        print(f"  NOTE: {note}")
    return 1 if RESULTS.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
