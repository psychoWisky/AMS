"""SAP Phase 1 (Security Spine), Checkpoint C — SAP_ADMIN role exclusivity at the APPLICATION layer.

Drives the REAL FastAPI app through `httpx.ASGITransport` (real JWT sessions, real endpoints):
  * `PATCH /auth/users/{id}` (update_user) — conflicts in both directions, direct legacy-role attempts;
  * `POST /auth/users/{id}/roles` (add_user_role) — conflicts in both directions;
  * `POST /auth/users` (create_user) — SAP administrators can be created, several of them;
  * `POST /auth/users/bulk-upload` and `POST /auth/faculty/bulk-upload` — SAP_ADMIN rejected;
  * `POST /auth/users/{id}/roles/replace` — the Super Admin-only, transactional, audited replace-role operation:
    success in both directions, validation (transition rules, held-role rules, destination department and
    single-holder rules), SAP-session revocation, audit record, atomic rollback, authorization;
  * concurrent role grants on real PostgreSQL;
  * regression: existing role-management behaviour (add HOD, update role, remove-only-role refusal).
The database triggers from migration 0052 remain the final safeguard (verified separately in
`test_sap_role_migration.py`); one test here shows they still catch a write that bypasses the application check.

Runs against the local development database in `.env` (never production); every row is `zztest_sapex_`-prefixed
and removed in `finally`. No email is sent by any endpoint exercised here.

Run with:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_role_exclusivity
"""
import asyncio
import hashlib
import io
import sys
import uuid

import httpx
import openpyxl
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from app.api.v1.endpoints import auth as auth_endpoints
from app.core.security import create_access_token
from app.db.base import AsyncSessionLocal
from app.main import app
from app.models.audit import AuditLog
from app.models.user import DEAN_ROLES, College, Department, RefreshToken, User, UserRole, UserRoleAssignment

_TAG = uuid.uuid4().hex[:6]
_PFX = "zztest_sapex_"
_DEVICE = "ZZTEST-sapex"
_PW = "ZZTestPassw0rd1"

SAP, FAC, HOD, STU = UserRole.SAP_ADMIN, UserRole.FACULTY, UserRole.HOD, UserRole.STUDENT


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
TOK: dict[str, str] = {}


# ── helpers ───────────────────────────────────────────────────────────────

def _email(key: str) -> str:
    return f"{_PFX}{key}_{_TAG}@avfu.ac.in"


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _call(method: str, url: str, token=None, **kw) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with _client() as c:
        return await c.request(method, f"/api/v1{url}", headers=headers, **kw)


async def _session_for(uid, scope=None) -> tuple[str, uuid.UUID]:
    rt = uuid.uuid4()
    async with AsyncSessionLocal() as db:
        db.add(RefreshToken(id=rt, user_id=uid, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(), device_info=_DEVICE, scope=scope))
        await db.commit()
    return create_access_token(str(uid), {"sid": str(rt)}), rt


async def _mk(key: str, role: UserRole, dept=None, *extra: tuple[UserRole, object]) -> uuid.UUID:
    """Create + commit a user in a consistent state: the primary role plus any extra (role, dept) assignments."""
    async with AsyncSessionLocal() as db:
        u = User(email=_email(key), first_name="ZZTEST", last_name=f"SAPEX{key}", role=role, is_active=True, is_verified=True,
                 department_id=dept.id if dept and role in (HOD, FAC) else None, must_change_password=False)
        db.add(u)
        await db.flush()
        pairs = [(role, dept), *extra]
        for r, d in pairs:
            college = None
            if r in DEAN_ROLES:      # a Dean role needs its college (migration 0088)
                college = College(name=f"ZZTEST Dean College {key}", code=f"ZZTCD{uuid.uuid4().hex[:10]}")
                db.add(college)
                await db.flush()
            db.add(UserRoleAssignment(user_id=u.id, role=r, department_id=d.id if d is not None and r in (HOD, FAC) else None, college_id=college.id if college else None))
        await db.commit()
        U[key] = u.id
    return U[key]


async def _state(uid) -> tuple[str, list[tuple[str, str | None]]]:
    async with AsyncSessionLocal() as db:
        legacy = (await db.execute(select(User.role).where(User.id == uid))).scalar_one()
        rows = (await db.execute(select(UserRoleAssignment.role, UserRoleAssignment.department_id).where(UserRoleAssignment.user_id == uid))).all()
    return legacy.value, sorted((r.value, str(d) if d else None) for r, d in rows)


async def _sessions(uid) -> list[tuple[str | None, bool]]:
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(RefreshToken.scope, RefreshToken.is_revoked).where(RefreshToken.user_id == uid).order_by(RefreshToken.scope.nulls_first(), RefreshToken.is_revoked))).all()
    return [(r[0], r[1]) for r in rows]


async def _audit(uid) -> list[AuditLog]:
    async with AsyncSessionLocal() as db:
        return list((await db.execute(select(AuditLog).where(AuditLog.entity_id == str(uid), AuditLog.action == "role_replaced"))).scalars().all())


def _roles_of(d: dict) -> list[str]:
    return d["assigned_roles"]


async def _replace(uid, from_role, to_role, department_id=None, reason=None, token=None):
    body = {"from_role": from_role.value, "to_role": to_role.value}
    if department_id is not None:
        body["department_id"] = str(department_id)
    if reason is not None:
        body["reason"] = reason
    return await _call("POST", f"/auth/users/{uid}/roles/replace", token or TOK["super"], json=body)


async def _add_role(uid, role, department_id=None, token=None):
    body = {"role": role.value}
    if department_id is not None:
        body["department_id"] = str(department_id)
    return await _call("POST", f"/auth/users/{uid}/roles", token or TOK["super"], json=body)


async def _patch(uid, body, token=None):
    return await _call("PATCH", f"/auth/users/{uid}", token or TOK["super"], json=body)


async def _setup() -> None:
    async with AsyncSessionLocal() as db:
        deps = (await db.execute(select(Department).order_by(Department.code).limit(2))).scalars().all()
        S["D1"], S["D2"] = deps[0], deps[1]
        S["admin_id"] = (await db.execute(select(User.id).where(User.role == UserRole.SUPER_ADMIN, User.is_active == True).limit(1))).scalar_one()  # noqa: E712
        S["real_dpgs_holder"] = (await db.execute(select(func.count()).select_from(UserRoleAssignment).where(UserRoleAssignment.role == UserRole.DPGS))).scalar_one() > 0
    TOK["super"], _ = await _session_for(S["admin_id"])
    await _mk("hodactor", HOD, S["D1"])
    await _mk("facactor", FAC, S["D1"])
    TOK["hod"], _ = await _session_for(U["hodactor"])
    TOK["fac"], _ = await _session_for(U["facactor"])


async def _drop(*keys: str) -> None:
    """Delete the named synthetic users (and their audit rows, sessions and assignments) immediately."""
    async with AsyncSessionLocal() as db:
        ids = [U[k] for k in keys if k in U]
        if ids:
            await db.execute(delete(AuditLog).where(AuditLog.entity_id.in_([str(i) for i in ids])))
            await db.execute(delete(RefreshToken).where(RefreshToken.user_id.in_(ids)))
            await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(ids)))
            await db.execute(delete(User).where(User.id.in_(ids)))
        await db.commit()


async def _teardown() -> None:
    async with AsyncSessionLocal() as db:
        ids = (await db.execute(select(User.id).where(User.email.like(f"{_PFX}%")))).scalars().all()
        if ids:
            await db.execute(delete(AuditLog).where(AuditLog.entity_id.in_([str(i) for i in ids])))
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


# ═══ 1. update_user (PATCH /auth/users/{id}) ═════════════════════════════════

async def t_update_user_cannot_make_a_user_with_another_role_an_sap_admin():
    uid = await _mk("u1", FAC, S["D1"])
    r = await _patch(uid, {"role": "sap_admin"})
    assert r.status_code == 409 and "exclusive" in r.json()["detail"], (r.status_code, r.text)
    assert await _state(uid) == ("faculty", [("faculty", str(S["D1"].id))]), "nothing may change on a rejected request"


async def t_update_user_cannot_add_another_role_to_an_sap_admin():
    uid = await _mk("u2", SAP)
    before = await _state(uid)
    for body in ({"role": "faculty"}, {"role": "hod", "department_id": str(S["D1"].id)}, {"role": "librarian"}, {"role": "super_admin"}):
        r = await _patch(uid, body)
        assert r.status_code == 409 and "exclusive" in r.json()["detail"], (body, r.status_code, r.text)
    assert await _state(uid) == before == ("sap_admin", [("sap_admin", None)])


async def t_update_user_on_a_user_with_two_roles_cannot_become_sap_admin():
    uid = await _mk("u3", FAC, S["D1"], (HOD, S["D1"]))
    r = await _patch(uid, {"role": "sap_admin"})
    assert r.status_code == 409, r.text
    assert (await _state(uid))[0] == "faculty"


async def t_update_user_noop_and_profile_edits_on_an_sap_admin_still_work():
    uid = await _mk("u4", SAP)
    r = await _patch(uid, {"role": "sap_admin"})
    assert r.status_code == 200, r.text
    r = await _patch(uid, {"mobile": "9876543210"})
    assert r.status_code == 200, r.text
    assert await _state(uid) == ("sap_admin", [("sap_admin", None)])


async def t_a_write_that_bypasses_the_application_check_is_still_rejected_by_the_database():
    """Direct legacy-role update attempt: the Python enum now has SAP_ADMIN, so a code path that skipped the
    application check could set it; the migration-0052 trigger must still reject it at commit."""
    uid = await _mk("u5", FAC, S["D1"])
    async with AsyncSessionLocal() as db:
        u = await db.get(User, uid)
        u.role = SAP
        try:
            await db.commit()
        except IntegrityError as e:
            assert "SAP_ADMIN is exclusive" in str(e.orig), str(e.orig)[:200]
            await db.rollback()
        else:
            raise AssertionError("the database accepted an SAP_ADMIN legacy role for a user holding another role")
    assert (await _state(uid))[0] == "faculty"


# ═══ 2. add_user_role (POST /auth/users/{id}/roles) ══════════════════════════

async def t_add_user_role_cannot_grant_sap_admin_to_a_user_with_another_role():
    uid = await _mk("a1", FAC, S["D1"])
    r = await _add_role(uid, SAP)
    assert r.status_code == 409 and "exclusive" in r.json()["detail"], (r.status_code, r.text)
    assert (await _state(uid))[1] == [("faculty", str(S["D1"].id))]


async def t_add_user_role_cannot_grant_another_role_to_an_sap_admin():
    uid = await _mk("a2", SAP)
    for role, dept in ((FAC, S["D1"].id), (HOD, S["D1"].id), (STU, None), (UserRole.LIBRARIAN, None), (UserRole.SUPER_ADMIN, None)):
        r = await _add_role(uid, role, dept)
        assert r.status_code == 409 and "exclusive" in r.json()["detail"], (role, r.status_code, r.text)
    assert await _state(uid) == ("sap_admin", [("sap_admin", None)])


async def t_add_user_role_sap_admin_rules_for_departments_and_duplicates():
    uid = await _mk("a3", SAP)
    r = await _add_role(uid, SAP, S["D1"].id)
    assert r.status_code == 400 and "institution-wide" in r.json()["detail"], (r.status_code, r.text)
    r = await _add_role(uid, SAP)
    assert r.status_code == 409 and "already exists" in r.json()["detail"], "re-granting the same SAP_ADMIN assignment is the ordinary duplicate error"
    assert await _state(uid) == ("sap_admin", [("sap_admin", None)])


async def t_add_user_role_ordinary_grants_still_work_regression():
    uid = await _mk("a4", FAC, S["D1"])
    r = await _add_role(uid, HOD, S["D1"].id)
    assert r.status_code == 201, r.text
    assert sorted(_roles_of(r.json())) == ["faculty", "hod"]
    r = await _add_role(uid, HOD, S["D1"].id)
    assert r.status_code == 409, "the existing duplicate-assignment rule is unchanged"


async def t_add_user_role_legacy_only_super_admin_is_protected():
    """Regression (Checkpoint C review): a LEGACY-ONLY Super Admin — legacy `User.role` SUPER_ADMIN and ZERO assignment rows
    (e.g. a seeded account that never logged in) — is a real, active Super Admin, but the old check looked only at assignment
    rows, so adding any role returned 201 and silently stripped its Super Admin authority (bypassing the last-Super-Admin
    protocol). It must now be refused with the same 409 as an assignment-based Super Admin, change nothing, and never touch the
    legacy role. Ordinary grants and the SAP_ADMIN cases are covered by the neighbouring tests."""
    from app.core.super_admin_guard import is_active_super_admin

    legacy_only = await _mk("a5", UserRole.SUPER_ADMIN)
    async with AsyncSessionLocal() as db:
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id == legacy_only))
        await db.commit()
    assert await _state(legacy_only) == ("super_admin", []), "precondition: legacy role only, zero assignment rows"
    async with AsyncSessionLocal() as db:
        assert await is_active_super_admin(db, legacy_only), "precondition: it counts as an active Super Admin"
    for role, dept in ((FAC, S["D1"].id), (HOD, S["D1"].id), (UserRole.LIBRARIAN, None), (STU, None), (SAP, None)):
        r = await _add_role(legacy_only, role, dept)
        assert r.status_code == 409 and "exclusive" in r.json()["detail"], (role, r.status_code, r.text)
    assert await _state(legacy_only) == ("super_admin", []), "nothing changed: legacy role intact, still no assignment rows"
    async with AsyncSessionLocal() as db:
        assert await is_active_super_admin(db, legacy_only), "its Super Admin authority was not stripped"

    # control: the assignment-based Super Admin keeps the same behaviour
    normal = await _mk("a5n", UserRole.SUPER_ADMIN)
    r = await _add_role(normal, UserRole.LIBRARIAN)
    assert r.status_code == 409 and "Super Admin is exclusive" in r.json()["detail"], (r.status_code, r.text)
    assert await _state(normal) == ("super_admin", [("super_admin", None)])


async def t_add_user_role_nonexistent_user_is_404():
    r = await _add_role(uuid.uuid4(), FAC, S["D1"].id)
    assert r.status_code == 404, (r.status_code, r.text)


# ═══ 3. create_user and multiple SAP administrators ═════════════════════════

async def t_create_user_can_create_several_sap_administrators():
    ids = []
    for i in range(3):
        r = await _call("POST", "/auth/users", TOK["super"], json={
            "email": _email(f"c{i}"), "password": _PW, "first_name": "ZZTEST", "last_name": f"SAPEXc{i}", "role": "sap_admin"})
        assert r.status_code == 201, (i, r.status_code, r.text)
        async with AsyncSessionLocal() as db:
            ids.append((await db.execute(select(User.id).where(User.email == _email(f"c{i}")))).scalar_one())
    for uid in ids:
        assert await _state(uid) == ("sap_admin", [("sap_admin", None)])
    async with AsyncSessionLocal() as db:
        n = (await db.execute(select(func.count()).select_from(UserRoleAssignment).where(UserRoleAssignment.role == SAP, UserRoleAssignment.user_id.in_(ids)))).scalar_one()
    assert n == 3, "SAP_ADMIN is not a single-holder role"


# ═══ 4. bulk upload ═════════════════════════════════════════════════════════

_COLS = ["First name", "Middle name", "Last name", "AVFU email", "Designation", "Role", "College", "Department", "Gender", "Mobile"]


def _xlsx(rows: list[list]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(_COLS)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def _upload(path: str, token: str, content: bytes) -> httpx.Response:
    async with _client() as c:
        return await c.post(f"/api/v1{path}", headers={"Authorization": f"Bearer {token}"},
                            files={"file": ("users.xlsx", content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})


async def t_bulk_upload_rejects_sap_admin_rows():
    sap_row = ["ZZTEST", "", "SapRow", f"{_PFX}bulk_sap_{_TAG}@avfu.ac.in", "Lecturer", "sap_admin", "x", "x", "", ""]
    fac_row = ["ZZTEST", "", "FacRow", f"{_PFX}bulk_fac_{_TAG}@avfu.ac.in", "Lecturer", "faculty", "x", "x", "", ""]
    r = await _upload("/auth/users/bulk-upload", TOK["super"], _xlsx([sap_row, fac_row]))
    assert r.status_code == 400, (r.status_code, r.text[:300])
    errs = r.json()["errors"]
    role_errs = [e for e in errs if e["column"] == "Role"]
    assert any("cannot be created through bulk upload" in e["error"] and e["value"] == "sap_admin" for e in role_errs), role_errs
    assert not any(e["row"] != min(x["row"] for x in role_errs) for e in role_errs), "only the sap_admin row has a Role finding"
    async with AsyncSessionLocal() as db:
        n = (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"{_PFX}bulk_%")))).scalar_one()
    assert n == 0, "an upload with a finding creates nothing"


async def t_hod_bulk_upload_rejects_sap_admin_rows_too():
    row = ["ZZTEST", "", "SapRow", f"{_PFX}bulk_hod_{_TAG}@avfu.ac.in", "Lecturer", "sap_admin", "x", "x", "", ""]
    r = await _upload("/auth/faculty/bulk-upload", TOK["hod"], _xlsx([row]))
    assert r.status_code == 400, (r.status_code, r.text[:300])
    assert any(e["column"] == "Role" for e in r.json()["errors"]), r.json()


# ═══ 5. replace-role — success ══════════════════════════════════════════════

async def t_replace_sap_admin_to_faculty_success_audit_and_session_revocation():
    uid = await _mk("r1", SAP)
    _, s_sap1 = await _session_for(uid, "sap")
    _, s_sap2 = await _session_for(uid, "sap")
    _, s_ams = await _session_for(uid, None)
    r = await _replace(uid, SAP, FAC, S["D1"].id, reason="moved to teaching")
    assert r.status_code == 200, (r.status_code, r.text)
    b = r.json()
    assert b["message"] == "Role replaced." and b["from_role"] == "sap_admin" and b["to_role"] == "faculty"
    assert b["sap_sessions_revoked"] == 2 and b["other_sessions_revoked"] == 0
    assert b["assigned_roles"] == ["faculty"] and len(b["assignments"]) == 1 and b["assignments"][0]["role"] == "faculty"
    assert await _state(uid) == ("faculty", [("faculty", str(S["D1"].id))])
    sess = await _sessions(uid)
    assert sess == [(None, False), ("sap", True), ("sap", True)], f"SAP sessions revoked, the ordinary session untouched: {sess}"
    async with AsyncSessionLocal() as db:
        home = (await db.execute(select(User.department_id).where(User.id == uid))).scalar_one()
    assert home == S["D1"].id, "the destination department becomes the home department when none was set (as create_user stores it)"
    a = await _audit(uid)
    assert len(a) == 1, a
    log = a[0]
    assert log.user_id == S["admin_id"] and log.entity_type == "user" and log.role_context == "super_admin"
    assert log.old_value == {"legacy_role": "sap_admin", "assignments": [{"role": "sap_admin", "department_id": None}]}, log.old_value
    assert log.new_value == {"legacy_role": "faculty", "assignments": [{"role": "faculty", "department_id": str(S["D1"].id)}]}, log.new_value
    m = log.metadata_
    assert m["from_role"] == "sap_admin" and m["to_role"] == "faculty" and m["reason"] == "moved to teaching"
    assert m["sap_sessions_revoked"] == 2 and m["ams_sessions_revoked"] == 0
    assert log.ip_address and log.user_agent and log.created_at


async def t_replace_faculty_to_sap_admin_success_revokes_all_sessions():
    uid = await _mk("r2", FAC, S["D1"])
    _, s_ams1 = await _session_for(uid, None)
    _, s_ams2 = await _session_for(uid, None)
    r = await _replace(uid, FAC, SAP)
    assert r.status_code == 200, (r.status_code, r.text)
    b = r.json()
    assert b["assigned_roles"] == ["sap_admin"] and b["sap_sessions_revoked"] == 0 and b["other_sessions_revoked"] == 2, b
    assert await _state(uid) == ("sap_admin", [("sap_admin", None)])
    assert await _sessions(uid) == [(None, True), (None, True)], "an account that becomes an SAP administrator keeps no ordinary AMS session"
    log = (await _audit(uid))[0]
    assert log.new_value == {"legacy_role": "sap_admin", "assignments": [{"role": "sap_admin", "department_id": None}]}
    assert log.metadata_["reason"] is None and log.metadata_["ams_sessions_revoked"] == 2


async def t_replace_hod_with_two_departments_to_sap_admin_removes_every_assignment_of_that_role():
    uid = await _mk("r3", HOD, S["D1"], (HOD, S["D2"]))
    r = await _replace(uid, HOD, SAP)
    assert r.status_code == 200, (r.status_code, r.text)
    assert await _state(uid) == ("sap_admin", [("sap_admin", None)])


async def t_replace_works_for_the_self_heal_state_legacy_role_without_an_assignment_row():
    uid = await _mk("r4", SAP)
    async with AsyncSessionLocal() as db:
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id == uid))
        await db.commit()
    assert await _state(uid) == ("sap_admin", [])
    r = await _replace(uid, SAP, UserRole.LIBRARIAN)
    assert r.status_code == 200, (r.status_code, r.text)
    assert await _state(uid) == ("librarian", [("librarian", None)])


async def t_replacing_one_sap_admin_leaves_the_others_untouched():
    a = await _mk("r5a", SAP)
    b = await _mk("r5b", SAP)
    assert (await _replace(a, SAP, UserRole.LIBRARIAN)).status_code == 200
    assert await _state(b) == ("sap_admin", [("sap_admin", None)])


# ═══ 6. replace-role — validation and authorization ═════════════════════════

async def t_replace_only_supports_transitions_involving_sap_admin():
    uid = await _mk("v1", FAC, S["D1"])
    for f, t in ((FAC, HOD), (SAP, SAP), (HOD, UserRole.LIBRARIAN)):
        r = await _replace(uid, f, t, S["D1"].id if t == HOD else None)
        assert r.status_code == 400 and "exactly one of from_role / to_role must be one" in r.json()["detail"], (f, t, r.status_code, r.text)
    assert (await _state(uid))[0] == "faculty"


async def t_replace_requires_the_account_to_hold_only_the_from_role():
    uid = await _mk("v2", FAC, S["D1"], (HOD, S["D1"]))
    r = await _replace(uid, FAC, SAP)
    assert r.status_code == 409 and "requires it to hold only faculty" in r.json()["detail"], (r.status_code, r.text)
    uid2 = await _mk("v3", FAC, S["D1"])
    r = await _replace(uid2, HOD, SAP)
    assert r.status_code == 409, (r.status_code, r.text)
    uid3 = await _mk("v4", SAP)
    r = await _replace(uid3, FAC, SAP)   # wrong from_role AND to_role is what they already are
    assert r.status_code == 409, (r.status_code, r.text)
    assert (await _state(uid))[1] == sorted([("faculty", str(S["D1"].id)), ("hod", str(S["D1"].id))])


async def t_replace_destination_department_rules_match_add_user_role():
    uid = await _mk("v5", SAP)
    before = await _state(uid)
    _, s = await _session_for(uid, "sap")
    cases = (
        (HOD, None, 400, "requires a department"),
        (FAC, uuid.uuid4(), 400, "department does not exist"),
        (UserRole.LIBRARIAN, S["D1"].id, 400, "institution-wide"),
    )
    for to, dept, code, text in cases:
        r = await _replace(uid, SAP, to, dept)
        assert r.status_code == code and text in r.json()["detail"], (to, r.status_code, r.text)
    assert await _state(uid) == before and await _sessions(uid) == [("sap", False)], "a rejected replacement changes nothing and revokes nothing"
    assert await _audit(uid) == []


async def t_replace_destination_single_holder_rule_matches_add_user_role():
    if S["real_dpgs_holder"]:
        a = await _mk("v6", SAP)
        r = await _replace(a, SAP, UserRole.DPGS)
        assert r.status_code == 409 and "already assigned" in r.json()["detail"], (r.status_code, r.text)
        return
    a = await _mk("v6", SAP)
    b = await _mk("v7", SAP)
    _, sb = await _session_for(b, "sap")
    try:
        r = await _replace(a, SAP, UserRole.DPGS)
        assert r.status_code == 200, (r.status_code, r.text)
        r = await _replace(b, SAP, UserRole.DPGS)
        assert r.status_code == 409 and "already assigned to" in r.json()["detail"], (r.status_code, r.text)
        assert await _state(b) == ("sap_admin", [("sap_admin", None)]) and await _sessions(b) == [("sap", False)] and await _audit(b) == []
    finally:
        await _drop("v6", "v7")   # release the synthetic DPGS holder so later tests can create their own


async def t_replace_is_super_admin_only():
    uid = await _mk("v8", SAP)
    before = await _state(uid)
    for who in ("hod", "fac"):
        r = await _replace(uid, SAP, UserRole.LIBRARIAN, token=TOK[who])
        assert r.status_code == 403, (who, r.status_code, r.text)
    r = await _call("POST", f"/auth/users/{uid}/roles/replace", None, json={"from_role": "sap_admin", "to_role": "librarian"})
    assert r.status_code == 403, (r.status_code, r.text)
    assert await _state(uid) == before and await _audit(uid) == []


async def t_replace_unknown_user_is_404_and_self_replacement_is_refused():
    r = await _replace(uuid.uuid4(), SAP, UserRole.LIBRARIAN)
    assert r.status_code == 404, (r.status_code, r.text)
    r = await _replace(S["admin_id"], UserRole.SUPER_ADMIN, SAP)
    assert r.status_code == 400 and "your own role" in r.json()["detail"], (r.status_code, r.text)
    assert (await _state(S["admin_id"]))[0] == "super_admin"


async def t_replace_request_validation():
    uid = await _mk("v9", SAP)
    for body in ({}, {"from_role": "sap_admin"}, {"from_role": "nonsense", "to_role": "faculty"}, {"from_role": "sap_admin", "to_role": "librarian", "reason": "x" * 501}):
        r = await _call("POST", f"/auth/users/{uid}/roles/replace", TOK["super"], json=body)
        assert r.status_code == 422, (body, r.status_code)


async def t_remove_user_role_still_refuses_to_remove_an_only_role_regression():
    uid = await _mk("v10", SAP)
    r = await _call("DELETE", f"/auth/users/{uid}/roles/sap_admin", TOK["super"])
    assert r.status_code == 400 and "only assigned role" in r.json()["detail"], (r.status_code, r.text)
    assert await _state(uid) == ("sap_admin", [("sap_admin", None)])


# ═══ 7. replace-role — atomicity ════════════════════════════════════════════

async def t_replace_is_atomic_any_failure_rolls_everything_back():
    uid = await _mk("t1", SAP)
    _, _s = await _session_for(uid, "sap")
    before_state, before_sessions = await _state(uid), await _sessions(uid)
    original = auth_endpoints._revoke_user_sessions

    async def boom(*a, **k):
        raise RuntimeError("simulated failure after the roles were already changed in the transaction")
    auth_endpoints._revoke_user_sessions = boom
    try:
        try:
            r = await _replace(uid, SAP, FAC, S["D1"].id)
            raise AssertionError(f"expected the simulated failure to propagate, got HTTP {r.status_code}")
        except RuntimeError as e:
            assert "simulated failure" in str(e)
    finally:
        auth_endpoints._revoke_user_sessions = original
    assert await _state(uid) == before_state, "role changes must be rolled back"
    assert await _sessions(uid) == before_sessions, "sessions must be untouched"
    assert await _audit(uid) == [], "no audit record may survive a rolled-back replacement"
    # and the operation works again once the failure is gone
    assert (await _replace(uid, SAP, FAC, S["D1"].id)).status_code == 200


# ═══ 8. concurrency ═════════════════════════════════════════════════════════

def _consistent(legacy: str, roles: list[tuple[str, str | None]]) -> bool:
    held = {legacy, *(r for r, _ in roles)}
    return held == {"sap_admin"} if "sap_admin" in held else True


async def t_concurrent_replace_and_add_role_exactly_one_wins():
    outcomes = []
    for i in range(8):
        uid = await _mk(f"k{i}", FAC, S["D1"])
        res = await asyncio.gather(_replace(uid, FAC, SAP), _add_role(uid, HOD, S["D1"].id))
        codes = sorted(r.status_code for r in res)
        wins = [r for r in res if r.status_code in (200, 201)]
        assert len(wins) == 1, f"iteration {i}: exactly one of the two requests must succeed, got {[(r.status_code, r.text[:90]) for r in res]}"
        assert all(r.status_code == 409 for r in res if r not in wins), codes
        legacy, roles = await _state(uid)
        assert _consistent(legacy, roles), f"iteration {i}: inconsistent final state {(legacy, roles)}"
        outcomes.append("replace" if legacy == "sap_admin" else "add")
    print(f"      (8 races: replace won {outcomes.count('replace')}, add-role won {outcomes.count('add')})")


async def t_concurrent_update_user_and_replace_exactly_one_wins():
    for i in range(6):
        uid = await _mk(f"m{i}", FAC, S["D1"])
        res = await asyncio.gather(_replace(uid, FAC, SAP), _patch(uid, {"role": "hod", "department_id": str(S["D1"].id)}))
        wins = [r for r in res if r.status_code == 200]
        assert len(wins) == 1, f"iteration {i}: {[(r.status_code, r.text[:90]) for r in res]}"
        assert all(r.status_code == 409 for r in res if r not in wins)
        legacy, roles = await _state(uid)
        assert _consistent(legacy, roles), (legacy, roles)


async def t_two_concurrent_identical_replacements_one_succeeds_one_conflicts():
    for i in range(5):
        uid = await _mk(f"n{i}", FAC, S["D1"])
        res = await asyncio.gather(_replace(uid, FAC, SAP), _replace(uid, FAC, SAP))
        assert sorted(r.status_code for r in res) == [200, 409], [(r.status_code, r.text[:100]) for r in res]
        assert await _state(uid) == ("sap_admin", [("sap_admin", None)])
        assert len(await _audit(uid)) == 1, "exactly one audit record for the one successful replacement"


# ═══ 9. who can create or obtain SAP_ADMIN (Checkpoint C security review) ═══

_SINGLE_HOLDER = {
    UserRole.VICE_CHANCELLOR, UserRole.DPGS, UserRole.REGISTRAR, UserRole.CONTROLLER_OF_EXAMINATION,
    UserRole.INCHARGE_ACADEMIC_CELL_PG_VETERINARY, UserRole.INCHARGE_ACADEMIC_CELL_UG_VETERINARY,
    UserRole.INCHARGE_ACADEMIC_CELL_PG_FISHERY, UserRole.INCHARGE_ACADEMIC_CELL_UG_FISHERY,
    UserRole.DEAN_VETERINARY, UserRole.DEAN_FISHERY, UserRole.ASSOCIATE_DEAN, UserRole.VCC_DIRECTOR,      # UG expansion (0083 / 0088): single-holder like the CoE
}
# Every role except SUPER_ADMIN (the only legitimate caller) and SAP_ADMIN itself.
_NON_SA_ROLES = [r for r in UserRole if r not in (UserRole.SUPER_ADMIN, UserRole.SAP_ADMIN, UserRole.SAP_FINANCE)]      # SAP_FINANCE (Phase 4) has its own suite: tests/test_sap_phase4_finance.py


def _route_roles(endpoint_name: str) -> set[str]:
    """The role set a route's `require_roles(...)` dependency allows, read from the REAL registered route."""
    from fastapi.routing import APIRoute
    found: list[set[str]] = []

    def walk(dep, out):
        for sub in dep.dependencies:
            fn = sub.call
            if getattr(fn, "__qualname__", "").startswith("require_roles.<locals>"):
                for cell in fn.__closure__ or ():
                    if isinstance(cell.cell_contents, tuple):
                        out.update(getattr(r, "value", r) for r in cell.cell_contents)
            walk(sub, out)
    for r in app.routes:
        if isinstance(r, APIRoute) and r.name == endpoint_name and r.path.startswith("/api/v1/auth"):
            s: set[str] = set()
            walk(r.dependant, s)
            found.append(s)
    assert len(found) == 1, f"{endpoint_name}: expected exactly one /auth route, found {len(found)}"
    return found[0]


async def t_role_granting_and_user_creating_routes_have_exactly_the_expected_authorization():
    expected = {
        "create_user": {"super_admin"}, "update_user": {"super_admin", "dpgs"},   # DPGS is limited to deactivating an External Examiner
        "add_user_role": {"super_admin"}, "remove_user_role": {"super_admin"}, "replace_user_role": {"super_admin"},
        "bulk_upload_users": {"super_admin"}, "admin_reset_password": {"super_admin"},
        "create_faculty": {"hod"}, "update_faculty": {"hod"}, "bulk_upload_faculty": {"hod"},
    }
    actual = {name: _route_roles(name) for name in expected}
    assert actual == expected, {n: (actual[n], expected[n]) for n in expected if actual[n] != expected[n]}


async def t_no_user_editing_schema_accepts_a_role_and_a_smuggled_role_is_ignored():
    from app.api.v1.endpoints.students import StudentUpdate
    for model in (auth_endpoints.UpdateMyProfileRequest, auth_endpoints.UpdateFacultyRequest, auth_endpoints.CreateFacultyRequest, StudentUpdate):
        assert not {"role", "roles", "assigned_roles"} & set(model.model_fields), f"{model.__name__} must not accept a role"
    uid = await _mk("s1", FAC, S["D1"])
    tok, _ = await _session_for(uid)
    r = await _call("PATCH", "/auth/me", tok, json={"role": "sap_admin", "assigned_roles": ["sap_admin"], "mobile": "9876500001"})
    assert r.status_code == 200, (r.status_code, r.text)
    assert await _state(uid) == ("faculty", [("faculty", str(S["D1"].id))]), "a smuggled role field must not change anything"
    stu = await _mk("s2", STU)
    r = await _call("PATCH", f"/students/{stu}", TOK["super"], json={"role": "sap_admin", "mobile": "9876500002"})
    assert r.status_code in (200, 422), (r.status_code, r.text)
    assert (await _state(stu))[0] == "student"


async def t_only_super_admin_can_create_or_obtain_sap_admin_every_other_role_is_refused():
    fac_target = await _mk("w_fac", FAC, S["D1"])
    ee_target = await _mk("w_ee", UserRole.EXTERNAL_EXAMINER)
    async with AsyncSessionLocal() as db:
        sap_before = (await db.execute(select(func.count()).select_from(UserRoleAssignment).where(UserRoleAssignment.role == SAP))).scalar_one()
    xlsx = _xlsx([["ZZTEST", "", "SapRow", f"{_PFX}w_bulk_{_TAG}@avfu.ac.in", "Lecturer", "sap_admin", "x", "x", "", ""]])
    tested, skipped = [], []
    for role in _NON_SA_ROLES:
        if role in _SINGLE_HOLDER:
            async with AsyncSessionLocal() as db:
                held = (await db.execute(select(func.count()).select_from(UserRoleAssignment).where(UserRoleAssignment.role == role))).scalar_one()
            if held:
                skipped.append(role.value)          # a real holder exists in this database; do not create a second one
                continue
        key = f"w_{role.value}"
        actor = await _mk(key, role, S["D1"] if role in (HOD, FAC) else None)
        tok, _ = await _session_for(actor)
        me = await _call("GET", "/auth/me", tok)
        assert me.status_code == 200 and me.json()["active_role"] == role.value, (role, me.status_code, me.text[:120])
        users_before = None
        async with AsyncSessionLocal() as db:
            users_before = (await db.execute(select(func.count()).select_from(User))).scalar_one()
        calls = [
            ("create_user", "POST", "/auth/users", {"json": {"email": _email(f"w_new_{role.value}"), "password": _PW, "first_name": "ZZTEST", "last_name": "x", "role": "sap_admin"}}),
            ("add_user_role", "POST", f"/auth/users/{fac_target}/roles", {"json": {"role": "sap_admin"}}),
            ("update_user", "PATCH", f"/auth/users/{fac_target}", {"json": {"role": "sap_admin"}}),
            ("update_user (examiner target)", "PATCH", f"/auth/users/{ee_target}", {"json": {"role": "sap_admin"}}),
            ("replace_user_role", "POST", f"/auth/users/{fac_target}/roles/replace", {"json": {"from_role": "faculty", "to_role": "sap_admin"}}),
        ]
        for label, method, url, kw in calls:
            r = await _call(method, url, tok, **kw)
            assert r.status_code == 403, f"{role.value} -> {label}: expected 403, got {r.status_code} {r.text[:140]}"
        r = await _upload("/auth/users/bulk-upload", tok, xlsx)
        assert r.status_code == 403, f"{role.value} -> bulk-upload: expected 403, got {r.status_code}"
        async with AsyncSessionLocal() as db:
            users_after = (await db.execute(select(func.count()).select_from(User))).scalar_one()
        assert users_after == users_before, f"{role.value}: a refused request must not create a user"
        tested.append(role.value)
    async with AsyncSessionLocal() as db:
        sap_after = (await db.execute(select(func.count()).select_from(UserRoleAssignment).where(UserRoleAssignment.role == SAP))).scalar_one()
    assert sap_after == sap_before, "no SAP_ADMIN assignment may appear"
    assert await _state(fac_target) == ("faculty", [("faculty", str(S["D1"].id))]) and (await _state(ee_target))[0] == "external_examiner"
    print(f"      (refused for {len(tested)} roles: {', '.join(tested)}" + (f"; skipped because a real holder exists: {', '.join(skipped)})" if skipped else ")"))
    assert len(tested) + len(skipped) == len(_NON_SA_ROLES) and len(tested) >= 9


async def t_unauthenticated_callers_cannot_create_or_obtain_sap_admin():
    uid = await _mk("w_un", FAC, S["D1"])
    for method, url, kw in (
        ("POST", "/auth/users", {"json": {"email": _email("w_un_new"), "password": _PW, "first_name": "Z", "last_name": "z", "role": "sap_admin"}}),
        ("POST", f"/auth/users/{uid}/roles", {"json": {"role": "sap_admin"}}),
        ("PATCH", f"/auth/users/{uid}", {"json": {"role": "sap_admin"}}),
        ("POST", f"/auth/users/{uid}/roles/replace", {"json": {"from_role": "faculty", "to_role": "sap_admin"}}),
    ):
        r = await _call(method, url, None, **kw)
        assert r.status_code == 403 and r.json()["detail"] == "Not authenticated", (url, r.status_code, r.text)
    r = await _upload("/auth/users/bulk-upload", "garbage-token", _xlsx([]))
    assert r.status_code == 401, r.status_code
    assert await _state(uid) == ("faculty", [("faculty", str(S["D1"].id))])


async def t_a_user_can_only_ever_acquire_sap_admin_by_creation_or_replace_not_by_grant():
    """Every existing account holds at least one role (the legacy User.role is NOT NULL), so the grant routes can
    never legitimately give SAP_ADMIN to an existing account: add_user_role/update_user reject it for every role a
    user can hold. Verified here for every non-SAP role, as Super Admin."""
    for i, role in enumerate(r for r in UserRole if r not in (UserRole.SAP_ADMIN, UserRole.SAP_FINANCE)):
        if role in _SINGLE_HOLDER:
            async with AsyncSessionLocal() as db:
                if (await db.execute(select(func.count()).select_from(UserRoleAssignment).where(UserRoleAssignment.role == role))).scalar_one():
                    continue
        if role == UserRole.SUPER_ADMIN:
            uid = await _mk(f"g{i}", UserRole.SUPER_ADMIN)
        else:
            uid = await _mk(f"g{i}", role, S["D1"] if role in (HOD, FAC) else None)
        before = await _state(uid)
        r1 = await _add_role(uid, SAP, None)
        r2 = await _patch(uid, {"role": "sap_admin"}) if role != STU else None   # student accounts are not editable through update_user
        assert r1.status_code == 409, (role, r1.status_code, r1.text)
        assert r2 is None or r2.status_code == 409, (role, r2.status_code, r2.text)
        assert await _state(uid) == before


async def t_replace_covers_a_super_admin_target_in_both_directions():
    """The from_role == SUPER_ADMIN branch (and a Super Admin destination) were previously unexercised. A synthetic
    Super Admin is converted out of and back into Super Admin; the REAL Super Admin accounts are never touched."""
    async with AsyncSessionLocal() as db:
        real_before = (await db.execute(select(func.count()).select_from(UserRoleAssignment).join(User, User.id == UserRoleAssignment.user_id)
                                        .where(UserRoleAssignment.role == UserRole.SUPER_ADMIN, ~User.email.like(f"{_PFX}%")))).scalar_one()
    assert real_before >= 1
    sa = await _mk("sa1", UserRole.SUPER_ADMIN)
    r = await _replace(sa, UserRole.SUPER_ADMIN, SAP)
    assert r.status_code == 200, (r.status_code, r.text)
    assert await _state(sa) == ("sap_admin", [("sap_admin", None)])
    r = await _replace(sa, SAP, UserRole.SUPER_ADMIN)
    assert r.status_code == 200, (r.status_code, r.text)
    assert await _state(sa) == ("super_admin", [("super_admin", None)])
    async with AsyncSessionLocal() as db:
        real_after = (await db.execute(select(func.count()).select_from(UserRoleAssignment).join(User, User.id == UserRoleAssignment.user_id)
                                       .where(UserRoleAssignment.role == UserRole.SUPER_ADMIN, ~User.email.like(f"{_PFX}%")))).scalar_one()
    assert real_after == real_before, "the real Super Admin assignments are untouched"
    assert (await _call("GET", "/auth/me", TOK["super"])).json()["active_role"] == "super_admin", "the acting Super Admin is unaffected"
    assert len(await _audit(sa)) == 2


TESTS = [
    ("update_user: cannot make a user holding another role an SAP admin (409, unchanged)", t_update_user_cannot_make_a_user_with_another_role_an_sap_admin),
    ("update_user: cannot add any other role to an SAP admin (faculty/hod/librarian/super_admin)", t_update_user_cannot_add_another_role_to_an_sap_admin),
    ("update_user: a user with two roles cannot become an SAP admin", t_update_user_on_a_user_with_two_roles_cannot_become_sap_admin),
    ("update_user: no-op role and profile edits on an SAP admin still work", t_update_user_noop_and_profile_edits_on_an_sap_admin_still_work),
    ("direct legacy-role write bypassing the application is still rejected by the database", t_a_write_that_bypasses_the_application_check_is_still_rejected_by_the_database),
    ("add_user_role: cannot grant SAP_ADMIN to a user with another role", t_add_user_role_cannot_grant_sap_admin_to_a_user_with_another_role),
    ("add_user_role: cannot grant any other role to an SAP admin", t_add_user_role_cannot_grant_another_role_to_an_sap_admin),
    ("add_user_role: SAP_ADMIN department rule and duplicate rule", t_add_user_role_sap_admin_rules_for_departments_and_duplicates),
    ("add_user_role: ordinary grants and duplicate rule unchanged (regression)", t_add_user_role_ordinary_grants_still_work_regression),
    ("add_user_role: a legacy-only Super Admin (zero assignment rows) is refused (409) and keeps its authority", t_add_user_role_legacy_only_super_admin_is_protected),
    ("add_user_role: unknown user -> 404", t_add_user_role_nonexistent_user_is_404),
    ("create_user: several SAP administrators can be created", t_create_user_can_create_several_sap_administrators),
    ("bulk upload (Super Admin): sap_admin rows rejected, nothing created", t_bulk_upload_rejects_sap_admin_rows),
    ("bulk upload (HOD): sap_admin rows rejected", t_hod_bulk_upload_rejects_sap_admin_rows_too),
    ("replace-role SAP_ADMIN -> faculty: success, audit record, SAP sessions revoked", t_replace_sap_admin_to_faculty_success_audit_and_session_revocation),
    ("replace-role faculty -> SAP_ADMIN: success, all sessions revoked, audit", t_replace_faculty_to_sap_admin_success_revokes_all_sessions),
    ("replace-role HOD@2 departments -> SAP_ADMIN removes every HOD assignment", t_replace_hod_with_two_departments_to_sap_admin_removes_every_assignment_of_that_role),
    ("replace-role works for the legacy-role-only (self-heal) state", t_replace_works_for_the_self_heal_state_legacy_role_without_an_assignment_row),
    ("replace-role leaves other SAP admins untouched", t_replacing_one_sap_admin_leaves_the_others_untouched),
    ("replace-role: only transitions involving SAP_ADMIN (400 otherwise)", t_replace_only_supports_transitions_involving_sap_admin),
    ("replace-role: the account must hold only the from-role (409)", t_replace_requires_the_account_to_hold_only_the_from_role),
    ("replace-role: destination department rules match add_user_role, nothing changes on rejection", t_replace_destination_department_rules_match_add_user_role),
    ("replace-role: destination single-holder rule matches add_user_role", t_replace_destination_single_holder_rule_matches_add_user_role),
    ("replace-role: Super Admin only (HOD, faculty, unauthenticated -> 403)", t_replace_is_super_admin_only),
    ("replace-role: unknown user 404; self-replacement refused", t_replace_unknown_user_is_404_and_self_replacement_is_refused),
    ("replace-role: request validation (422)", t_replace_request_validation),
    ("remove_user_role: still refuses to remove an only role (regression)", t_remove_user_role_still_refuses_to_remove_an_only_role_regression),
    ("replace-role: atomic — a failure after the changes rolls everything back", t_replace_is_atomic_any_failure_rolls_everything_back),
    ("concurrency: replace vs add_user_role on the same user — exactly one wins", t_concurrent_replace_and_add_role_exactly_one_wins),
    ("concurrency: replace vs update_user on the same user — exactly one wins", t_concurrent_update_user_and_replace_exactly_one_wins),
    ("concurrency: two identical replacements — one succeeds, one conflicts, one audit record", t_two_concurrent_identical_replacements_one_succeeds_one_conflicts),
    ("authorization: role-granting and user-creating routes have exactly the expected role sets", t_role_granting_and_user_creating_routes_have_exactly_the_expected_authorization),
    ("no user-editing schema accepts a role; a smuggled role field is ignored", t_no_user_editing_schema_accepts_a_role_and_a_smuggled_role_is_ignored),
    ("every non-Super-Admin role is refused (403) on every route that could create/grant SAP_ADMIN", t_only_super_admin_can_create_or_obtain_sap_admin_every_other_role_is_refused),
    ("unauthenticated callers cannot create or obtain SAP_ADMIN", t_unauthenticated_callers_cannot_create_or_obtain_sap_admin),
    ("grant routes can never give SAP_ADMIN to an existing account of ANY role (incl. Super Admin)", t_a_user_can_only_ever_acquire_sap_admin_by_creation_or_replace_not_by_grant),
    ("replace-role: a Super Admin target converts out and back; real Super Admins untouched", t_replace_covers_a_super_admin_target_in_both_directions),
]


async def main() -> int:
    print(f"SAP role exclusivity (application layer) — tag {_TAG}")
    try:
        await _setup()
        for name, fn in TESTS:
            await _run(name, fn)
    finally:
        await _teardown()
        async with AsyncSessionLocal() as db:
            left = (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"{_PFX}%")))).scalar_one()
            left_audit = (await db.execute(select(func.count()).select_from(AuditLog).where(AuditLog.action == "role_replaced"))).scalar_one()
        print(f"cleanup: {left} leftover {_PFX} users | role_replaced audit rows remaining in the database: {left_audit}")
    print(f"\n{len(RESULTS.passed)} passed, {len(RESULTS.failed)} failed")
    for n, d in RESULTS.failed:
        print(f"  FAILED: {n} — {d}")
    return 1 if RESULTS.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
