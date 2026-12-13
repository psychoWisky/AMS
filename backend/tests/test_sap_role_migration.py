"""SAP role migrations 0052 (SAP_ADMIN) and 0061 (SAP_FINANCE) - database-level verification on a DISPOSABLE database.

The 0052-era version of this file asserted the pre-Finance snapshot against the shared development database. It now runs on the disposable
loopback clone that `tests/sap_harness.py` creates (the development schema is only its read-only template; the clone is brought to the repository's
migration head by Alembic), verifies the HEAD schema (enum labels, single-holder index, role master rows, exclusivity triggers) with the same strict
assertions, and adds the Finance-role scenarios: upgrade from the pre-0061 schema with an existing SAP_ADMIN, Finance single-holder and exclusivity
(both directions, direct SQL), replacement into / out of Finance, a FAILED migration chain rolling back as a whole, and the downgrade protection while a
Finance holder exists. Every row is prefixed `zztest_sapmig_` and removed in `finally`.

Run with:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_role_migration
Optional mutation proof (disposable database only): `--mutate-lock` replaces the guard function WITHOUT its advisory lock, shows the race then breaks
the invariant, and restores + verifies the original function.
"""
from tests.sap_harness import *  # noqa: F401,F403  (creates + verifies the disposable database and points the application at it - must come first)
from tests import sap_harness as H
import os
import socket
import subprocess
from urllib.parse import urlparse
import asyncio
import hashlib
import sys
import uuid

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.db.base import AsyncSessionLocal

_TAG = uuid.uuid4().hex[:6]
_PFX = "zztest_sapmig_"

ORIGINAL_LABELS = [
    'SUPER_ADMIN', 'VICE_CHANCELLOR', 'DPGS', 'INCHARGE_ACADEMIC_CELL_PG_VETERINARY', 'INCHARGE_ACADEMIC_CELL_UG_VETERINARY',
    'INCHARGE_ACADEMIC_CELL_PG_FISHERY', 'INCHARGE_ACADEMIC_CELL_UG_FISHERY', 'REGISTRAR', 'HOD', 'FACULTY', 'STUDENT',
    'EXTERNAL_EXAMINER', 'LIBRARIAN', 'CONTROLLER_OF_EXAMINATION',
]
UG_LABELS = ['VCC_DIRECTOR', 'DEAN_VETERINARY', 'DEAN_FISHERY', 'ASSOCIATE_DEAN']       # 0083 / 0088: appended after SAP_FINANCE, single-holder
HEAD_LABELS = ORIGINAL_LABELS + ["SAP_ADMIN", "SAP_FINANCE"] + UG_LABELS

# Captured from the live database BEFORE the migration was applied (Checkpoint B pre-state snapshot).
EXPECTED_SINGLE_HOLDER_DEF = (
    "CREATE UNIQUE INDEX uq_user_role_assignment_single_holder ON public.ams_user_role_assignments USING btree (role) "
    "WHERE (role = ANY (ARRAY['INCHARGE_ACADEMIC_CELL_PG_VETERINARY'::ams_user_role, 'INCHARGE_ACADEMIC_CELL_UG_VETERINARY'::ams_user_role, "
    "'INCHARGE_ACADEMIC_CELL_PG_FISHERY'::ams_user_role, 'INCHARGE_ACADEMIC_CELL_UG_FISHERY'::ams_user_role, 'DPGS'::ams_user_role, "
    "'VICE_CHANCELLOR'::ams_user_role, 'REGISTRAR'::ams_user_role, 'CONTROLLER_OF_EXAMINATION'::ams_user_role]))"
)
EXPECTED_OTHER_INDEXES = {
    "ams_user_role_assignments_pkey": "CREATE UNIQUE INDEX ams_user_role_assignments_pkey ON public.ams_user_role_assignments USING btree (id)",
    "ix_user_role_assignments_user_id": "CREATE INDEX ix_user_role_assignments_user_id ON public.ams_user_role_assignments USING btree (user_id)",
    "uq_user_role_assignment": "CREATE UNIQUE INDEX uq_user_role_assignment ON public.ams_user_role_assignments USING btree (user_id, role, department_id)",
    "uq_user_role_assignment_global": "CREATE UNIQUE INDEX uq_user_role_assignment_global ON public.ams_user_role_assignments USING btree (user_id, role) WHERE (department_id IS NULL)",
    "uq_role_assignment_dean_college": "CREATE UNIQUE INDEX uq_role_assignment_dean_college ON public.ams_user_role_assignments USING btree (college_id) WHERE (college_id IS NOT NULL)",   # 0088
}


class _Results:
    def __init__(self):
        self.passed: list[str] = []
        self.failed: list[tuple[str, str]] = []

    def record(self, name: str, ok: bool, detail: str = "") -> None:
        (self.passed if ok else self.failed).append(name if ok else (name, detail))
        print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


RESULTS = _Results()
EXCLUSIVE_MSG = "SAP_ADMIN is exclusive"


# ── helpers (raw SQL, explicit enum casts) ───────────────────────────────────

async def _new_user(s, key: str, legacy: str) -> uuid.UUID:
    uid = uuid.uuid4()
    await s.execute(text(
        "INSERT INTO ams_users (id, email, first_name, last_name, role, is_active, is_verified, must_change_password, created_at, updated_at) "
        "VALUES (:id, :email, 'ZZTEST', :ln, CAST(:role AS ams_user_role), true, true, false, now(), now())"
    ), {"id": uid, "email": f"{_PFX}{key}_{_TAG}@avfu.ac.in", "ln": f"SAPMIG{key}", "role": legacy})
    return uid


async def _assign(s, uid, role: str) -> uuid.UUID:
    aid = uuid.uuid4()
    await s.execute(text(
        "INSERT INTO ams_user_role_assignments (id, user_id, role, assigned_at) VALUES (:id, :u, CAST(:r AS ams_user_role), now())"
    ), {"id": aid, "u": uid, "r": role})
    return aid


async def _make(key: str, legacy: str, *assignments: str) -> uuid.UUID:
    """Create + commit a user in a CONSISTENT state."""
    async with AsyncSessionLocal() as s:
        uid = await _new_user(s, key, legacy)
        for r in assignments:
            await _assign(s, uid, r)
        await s.commit()
    return uid


async def _state(uid) -> tuple[str, list[str]]:
    async with AsyncSessionLocal() as s:
        legacy = (await s.execute(text("SELECT role::text FROM ams_users WHERE id=:u"), {"u": uid})).scalar_one()
        roles = (await s.execute(text("SELECT role::text FROM ams_user_role_assignments WHERE user_id=:u ORDER BY role::text"), {"u": uid})).scalars().all()
    return legacy, list(roles)


async def _expect_violation(work, *, immediate: bool = False) -> str:
    """Run `work(session)` and commit; the database must reject it with the SAP_ADMIN exclusivity error. Returns the message."""
    async with AsyncSessionLocal() as s:
        try:
            await work(s)
            if immediate:
                await s.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
            await s.commit()
        except IntegrityError as e:
            await s.rollback()
            msg = str(e.orig)
            assert EXCLUSIVE_MSG in msg, f"rejected, but not by the exclusivity guard: {msg[:200]}"
            return msg
    raise AssertionError("the database accepted a state that violates SAP_ADMIN exclusivity")


async def _expect_ok(work) -> None:
    async with AsyncSessionLocal() as s:
        await work(s)
        await s.commit()


async def _teardown() -> None:
    async with AsyncSessionLocal() as s:
        ids = (await s.execute(text("SELECT id FROM ams_users WHERE email LIKE :p"), {"p": f"{_PFX}%"})).scalars().all()
        if ids:
            await s.execute(text("DELETE FROM ams_refresh_tokens WHERE user_id = ANY(:ids)"), {"ids": ids})
            await s.execute(text("DELETE FROM ams_user_role_assignments WHERE user_id = ANY(:ids)"), {"ids": ids})
            await s.execute(text("DELETE FROM ams_users WHERE id = ANY(:ids)"), {"ids": ids})
        await s.commit()


async def _run(name, fn):
    try:
        await fn()
        RESULTS.record(name, True)
    except Exception as e:  # noqa: BLE001
        RESULTS.record(name, False, f"{type(e).__name__}: {e}")


# ═══ 1. schema objects ══════════════════════════════════════════════════════

async def t_enum_has_the_14_original_labels_in_order_plus_sap_admin_and_sap_finance():
    async with AsyncSessionLocal() as s:
        labels = (await s.execute(text(
            "SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid=e.enumtypid WHERE t.typname='ams_user_role' ORDER BY e.enumsortorder"))).scalars().all()
    assert list(labels) == HEAD_LABELS, list(labels)


async def t_enum_is_used_by_exactly_the_two_role_columns():
    async with AsyncSessionLocal() as s:
        cols = (await s.execute(text(
            "SELECT attrelid::regclass::text || '.' || attname FROM pg_attribute WHERE atttypid='ams_user_role'::regtype AND attnum>0 "
            "AND NOT attisdropped AND attrelid IN (SELECT oid FROM pg_class WHERE relkind='r') ORDER BY 1"))).scalars().all()
    assert list(cols) == ["ams_user_role_assignments.role", "ams_users.role"], list(cols)


async def t_single_holder_index_is_the_pre_migration_capture_plus_sap_finance_and_excludes_sap_admin():
    async with AsyncSessionLocal() as s:
        d = (await s.execute(text("SELECT indexdef FROM pg_indexes WHERE indexname='uq_user_role_assignment_single_holder'"))).scalar_one()
    assert d == EXPECTED_SINGLE_HOLDER_DEF.replace("'CONTROLLER_OF_EXAMINATION'::ams_user_role]))", "'CONTROLLER_OF_EXAMINATION'::ams_user_role, 'SAP_FINANCE'::ams_user_role, 'VCC_DIRECTOR'::ams_user_role, 'DEAN_VETERINARY'::ams_user_role, 'DEAN_FISHERY'::ams_user_role, 'ASSOCIATE_DEAN'::ams_user_role]))"), d
    assert "SAP_ADMIN" not in d, "SAP_ADMIN stays multi-holder"
    assert "'SAP_FINANCE'::ams_user_role" in d, "SAP_FINANCE is single-holder"


async def t_the_other_role_assignment_indexes_are_unchanged():
    async with AsyncSessionLocal() as s:
        rows = dict((await s.execute(text(
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename='ams_user_role_assignments' AND indexname <> 'uq_user_role_assignment_single_holder'"))).all())
    assert rows == EXPECTED_OTHER_INDEXES, rows


async def t_role_master_rows_exist_once_and_the_14_others_remain():
    async with AsyncSessionLocal() as s:
        rows = (await s.execute(text("SELECT code, name, is_system, is_active FROM ams_roles ORDER BY code"))).all()
    by = {r[0]: r for r in rows}
    assert list(by.keys()).count("SAP_ADMIN") == 1 and list(by.keys()).count("SAP_FINANCE") == 1 and len(rows) == len(by), "SAP_ADMIN / SAP_FINANCE master rows must exist exactly once"
    assert by["SAP_FINANCE"][2] is True and by["SAP_FINANCE"][3] is True, by["SAP_FINANCE"]
    assert tuple(by["SAP_ADMIN"][1:]) == ("SAP Administrator", True, True), by["SAP_ADMIN"]
    for code in ORIGINAL_LABELS:
        assert code in by, f"master row {code} must remain"
    assert len(rows) == 20 and all(c in by for c in UG_LABELS), len(rows)      # + VCC_DIRECTOR (0083), the three Deans (0088)


async def t_refresh_scope_column_and_check_constraint():
    async with AsyncSessionLocal() as s:
        col = (await s.execute(text(
            "SELECT data_type, character_maximum_length, is_nullable FROM information_schema.columns WHERE table_name='ams_refresh_tokens' AND column_name='scope'"))).one()
        con = (await s.execute(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname='ck_refresh_token_scope'"))).scalar_one()
        default = (await s.execute(text(
            "SELECT column_default FROM information_schema.columns WHERE table_name='ams_refresh_tokens' AND column_name='scope'"))).scalar_one()
    assert tuple(col) == ("character varying", 20, "YES"), tuple(col)
    assert "scope IS NULL" in con and "'sap'" in con, con
    # "Existing rows stay NULL" = an ordinary AMS session (one written WITHOUT a scope, exactly as every AMS login did before SAP existed) is NULL, so the column must have
    # no default. This is checked on a row written here instead of by counting the clone's rows: the clone of a USED development database also carries the SAP-scoped
    # sessions of real SAP logins, which are legitimate and say nothing about what the migration did to older rows.
    assert default is None, f"the scope column must have no default (found {default!r}): older / ordinary sessions would not be NULL"
    uid = await _make("scopelegacy", "FACULTY", "FACULTY")
    sid = uuid.uuid4()
    async with AsyncSessionLocal() as s:
        await s.execute(text("INSERT INTO ams_refresh_tokens (id, user_id, token_hash, is_revoked, created_at) VALUES (:id,:u,:h,false,now())"),
                        {"id": sid, "u": uid, "h": hashlib.sha256(uuid.uuid4().bytes).hexdigest()})
        await s.commit()
        legacy_scope = (await s.execute(text("SELECT scope FROM ams_refresh_tokens WHERE id = :id"), {"id": sid})).scalar_one()
        other = (await s.execute(text("SELECT DISTINCT scope FROM ams_refresh_tokens WHERE scope IS NOT NULL"))).scalars().all()
    assert legacy_scope is None, "a session written without a scope (an ordinary AMS session) must have a NULL scope"
    assert set(other) <= {"sap"}, f"the only non-NULL scope that can exist is 'sap': {other}"


async def t_refresh_scope_values_are_enforced():
    uid = await _make("scope", "FACULTY", "FACULTY")

    async def insert(scope):
        async with AsyncSessionLocal() as s:
            await s.execute(text(
                "INSERT INTO ams_refresh_tokens (id, user_id, token_hash, is_revoked, created_at, scope) VALUES (:id,:u,:h,false,now(),:sc)"
            ), {"id": uuid.uuid4(), "u": uid, "h": hashlib.sha256(uuid.uuid4().bytes).hexdigest(), "sc": scope})
            await s.commit()
    await insert(None)
    await insert("sap")
    for bad in ("ams", "SAP", "", "sap "):
        try:
            await insert(bad)
        except IntegrityError:
            continue
        raise AssertionError(f"scope {bad!r} must be rejected by the check constraint")


async def t_guard_functions_and_triggers_are_defined_deferred_and_cover_insert_update_delete():
    async with AsyncSessionLocal() as s:
        trg = {r[0]: r for r in (await s.execute(text(
            "SELECT tgname, tgrelid::regclass::text, tgdeferrable, tginitdeferred, pg_get_triggerdef(oid) FROM pg_trigger "
            "WHERE tgname IN ('ams_trg_sap_admin_exclusive_assignment','ams_trg_sap_admin_exclusive_user')"))).all()}
        fns = (await s.execute(text(
            "SELECT proname FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' ORDER BY 1"))).scalars().all()
    assert set(trg) == {"ams_trg_sap_admin_exclusive_assignment", "ams_trg_sap_admin_exclusive_user"}, set(trg)
    a, u = trg["ams_trg_sap_admin_exclusive_assignment"], trg["ams_trg_sap_admin_exclusive_user"]
    assert a[1] == "ams_user_role_assignments" and u[1] == "ams_users"
    for t in (a, u):
        assert t[2] is True and t[3] is True, "DEFERRABLE INITIALLY DEFERRED"
        assert "FOR EACH ROW" in t[4] and "AFTER" in t[4]
        for ev in ("INSERT", "UPDATE", "DELETE"):
            assert ev in t[4], f"{t[0]} must cover {ev}: {t[4]}"
    assert "UPDATE OF role" in u[4], u[4]
    assert set(fns) >= {"ams_sap_admin_exclusive_check", "ams_sap_admin_exclusive_on_assignment", "ams_sap_admin_exclusive_on_user"}, fns


# ═══ 2. multiple SAP administrators; other single-holder roles unaffected ═══

async def t_multiple_sap_administrators_are_permitted():
    ids = [await _make(f"multi{i}", "SAP_ADMIN", "SAP_ADMIN") for i in range(3)]
    for uid in ids:
        assert await _state(uid) == ("SAP_ADMIN", ["SAP_ADMIN"])
    async with AsyncSessionLocal() as s:
        n = (await s.execute(text("SELECT count(*) FROM ams_user_role_assignments WHERE role::text='SAP_ADMIN' AND user_id = ANY(:ids)"), {"ids": ids})).scalar_one()
    assert n == 3, "the single-holder index must not apply to SAP_ADMIN"


async def t_existing_single_holder_roles_still_allow_only_one_holder():
    async with AsyncSessionLocal() as s:
        existing = (await s.execute(text("SELECT count(*) FROM ams_user_role_assignments WHERE role::text='DPGS'"))).scalar_one()
    if existing:
        return  # a real DPGS holder exists in this database; do not touch it
    a = await _make("dpgs1", "FACULTY", "FACULTY")
    b = await _make("dpgs2", "FACULTY", "FACULTY")
    await _expect_ok(lambda s: _assign(s, a, "DPGS"))
    try:
        await _expect_ok(lambda s: _assign(s, b, "DPGS"))
    except IntegrityError as e:
        assert "uq_user_role_assignment_single_holder" in str(e.orig), str(e.orig)[:200]
        return
    raise AssertionError("a second DPGS holder was accepted: the single-holder index is broken")


# ═══ 3. exclusivity through DIRECT SQL ═══════════════════════════════════════

async def t_grant_sap_admin_assignment_to_a_user_holding_another_role_is_rejected():
    uid = await _make("g1", "FACULTY", "FACULTY")
    msg = await _expect_violation(lambda s: _assign(s, uid, "SAP_ADMIN"))
    assert "sqlstate" in msg.lower() or "SAP_ADMIN" in msg
    assert await _state(uid) == ("FACULTY", ["FACULTY"]), "a rejected commit changes nothing"


async def t_grant_another_role_to_an_sap_admin_is_rejected():
    uid = await _make("g2", "SAP_ADMIN", "SAP_ADMIN")
    await _expect_violation(lambda s: _assign(s, uid, "HOD"))
    await _expect_violation(lambda s: _assign(s, uid, "STUDENT"))
    assert await _state(uid) == ("SAP_ADMIN", ["SAP_ADMIN"])


async def t_set_the_legacy_role_to_sap_admin_on_a_user_with_other_assignments_is_rejected():
    uid = await _make("g3", "FACULTY", "FACULTY")
    await _expect_violation(lambda s: s.execute(text("UPDATE ams_users SET role=CAST('SAP_ADMIN' AS ams_user_role) WHERE id=:u"), {"u": uid}))
    assert await _state(uid) == ("FACULTY", ["FACULTY"])


async def t_change_an_sap_admins_legacy_role_while_its_assignment_remains_is_rejected():
    uid = await _make("g4", "SAP_ADMIN", "SAP_ADMIN")
    await _expect_violation(lambda s: s.execute(text("UPDATE ams_users SET role=CAST('FACULTY' AS ams_user_role) WHERE id=:u"), {"u": uid}))
    assert await _state(uid) == ("SAP_ADMIN", ["SAP_ADMIN"])


async def t_update_an_assignments_role_to_sap_admin_is_rejected():
    uid = await _make("g5", "FACULTY", "FACULTY")
    await _expect_violation(lambda s: s.execute(text(
        "UPDATE ams_user_role_assignments SET role=CAST('SAP_ADMIN' AS ams_user_role) WHERE user_id=:u"), {"u": uid}))
    assert await _state(uid) == ("FACULTY", ["FACULTY"])


async def t_inserting_a_user_with_a_legacy_sap_admin_role_and_another_assignment_is_rejected():
    async def work(s):
        uid = await _new_user(s, "g6", "SAP_ADMIN")
        await _assign(s, uid, "FACULTY")
    await _expect_violation(work)
    async with AsyncSessionLocal() as s:
        n = (await s.execute(text("SELECT count(*) FROM ams_users WHERE email=:e"), {"e": f"{_PFX}g6_{_TAG}@avfu.ac.in"})).scalar_one()
    assert n == 0, "the whole transaction was rolled back"


async def t_moving_an_assignment_onto_an_sap_admin_is_rejected():
    admin = await _make("g7a", "SAP_ADMIN", "SAP_ADMIN")
    fac = await _make("g7b", "FACULTY", "FACULTY", "HOD")
    await _expect_violation(lambda s: s.execute(text(
        "UPDATE ams_user_role_assignments SET user_id=:a WHERE user_id=:f AND role::text='HOD'"), {"a": admin, "f": fac}))
    assert await _state(admin) == ("SAP_ADMIN", ["SAP_ADMIN"]) and await _state(fac) == ("FACULTY", ["FACULTY", "HOD"])


async def t_a_legacy_sap_admin_with_no_assignment_row_is_allowed_but_then_cannot_gain_another_role():
    uid = await _make("g8", "SAP_ADMIN")          # the self-heal state: legacy role only
    assert await _state(uid) == ("SAP_ADMIN", [])
    await _expect_violation(lambda s: _assign(s, uid, "FACULTY"))
    await _expect_ok(lambda s: _assign(s, uid, "SAP_ADMIN"))   # the matching assignment the self-heal would create
    assert await _state(uid) == ("SAP_ADMIN", ["SAP_ADMIN"])


async def t_consistent_creation_of_an_sap_admin_in_one_transaction_is_allowed():
    async def work(s):
        uid = await _new_user(s, "g9", "SAP_ADMIN")
        await _assign(s, uid, "SAP_ADMIN")
    await _expect_ok(work)


# ═══ 4. deferral semantics and the replace transition ═══════════════════════

async def t_replace_sap_admin_with_another_role_in_one_transaction_is_allowed_in_any_statement_order():
    uid = await _make("r1", "SAP_ADMIN", "SAP_ADMIN")

    async def forward(s):   # legacy first, then the assignments (transiently inconsistent until commit)
        await s.execute(text("UPDATE ams_users SET role=CAST('FACULTY' AS ams_user_role) WHERE id=:u"), {"u": uid})
        await _assign(s, uid, "FACULTY")
        await s.execute(text("DELETE FROM ams_user_role_assignments WHERE user_id=:u AND role::text='SAP_ADMIN'"), {"u": uid})
    await _expect_ok(forward)
    assert await _state(uid) == ("FACULTY", ["FACULTY"])

    async def backward(s):  # the reverse transition, assignments first
        await s.execute(text("DELETE FROM ams_user_role_assignments WHERE user_id=:u AND role::text='FACULTY'"), {"u": uid})
        await _assign(s, uid, "SAP_ADMIN")
        await s.execute(text("UPDATE ams_users SET role=CAST('SAP_ADMIN' AS ams_user_role) WHERE id=:u"), {"u": uid})
    await _expect_ok(backward)
    assert await _state(uid) == ("SAP_ADMIN", ["SAP_ADMIN"])


async def t_the_check_is_deferred_until_commit_but_set_constraints_immediate_runs_it_early():
    uid = await _make("r2", "FACULTY", "FACULTY")
    async with AsyncSessionLocal() as s:
        await _assign(s, uid, "SAP_ADMIN")       # transiently inconsistent — no error yet
        try:
            await s.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        except IntegrityError as e:
            assert EXCLUSIVE_MSG in str(e.orig)
            await s.rollback()
        else:
            raise AssertionError("SET CONSTRAINTS ALL IMMEDIATE must run the deferred check")
    assert await _state(uid) == ("FACULTY", ["FACULTY"])


async def t_deleting_assignments_and_users_is_allowed_and_cascades_cleanly():
    uid = await _make("d1", "SAP_ADMIN", "SAP_ADMIN")
    await _expect_ok(lambda s: s.execute(text("DELETE FROM ams_user_role_assignments WHERE user_id=:u"), {"u": uid}))
    assert await _state(uid) == ("SAP_ADMIN", []), "deleting the only assignment leaves the self-heal state, which is permitted"
    uid2 = await _make("d2", "SAP_ADMIN", "SAP_ADMIN")
    await _expect_ok(lambda s: s.execute(text("DELETE FROM ams_users WHERE id=:u"), {"u": uid2}))   # cascades to the assignment
    async with AsyncSessionLocal() as s:
        assert (await s.execute(text("SELECT count(*) FROM ams_user_role_assignments WHERE user_id=:u"), {"u": uid2})).scalar_one() == 0


# ═══ 5. concurrency ═════════════════════════════════════════════════════════

async def _race_once(first: str) -> dict:
    """Deterministic write-skew attempt. T1 turns the user into an SAP admin; T2 gives the same user another role.
    Each is consistent in isolation. T1 runs its check (SET CONSTRAINTS ALL IMMEDIATE) while holding its changes
    uncommitted; T2 then tries the same. Returns what happened."""
    uid = await _make(f"race_{first}_{uuid.uuid4().hex[:4]}", "FACULTY")
    s1, s2 = AsyncSessionLocal(), AsyncSessionLocal()
    out = {"uid": uid}
    try:
        t1, t2 = (s1, s2) if first == "sap" else (s2, s1)     # t1 = the transaction that checks FIRST
        # SAP transaction: legacy -> SAP_ADMIN + SAP assignment (consistent alone).
        async def sap_work(s):
            await s.execute(text("UPDATE ams_users SET role=CAST('SAP_ADMIN' AS ams_user_role) WHERE id=:u"), {"u": uid})
            await _assign(s, uid, "SAP_ADMIN")
        # Other transaction: add a HOD assignment (legacy stays FACULTY; consistent alone).
        async def other_work(s):
            await _assign(s, uid, "HOD")
        await (sap_work if first == "sap" else other_work)(t1)
        await (other_work if first == "sap" else sap_work)(t2)
        await t1.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))          # T1's check passes (and takes the per-user lock)
        task = asyncio.create_task(t2.execute(text("SET CONSTRAINTS ALL IMMEDIATE")))
        await asyncio.sleep(1.0)
        out["t2_blocked_while_t1_uncommitted"] = not task.done()
        await t1.commit()                                                 # releases the lock
        try:
            await asyncio.wait_for(task, timeout=15)
            out["t2_result"] = "passed"
            await t2.commit()
        except IntegrityError as e:
            out["t2_result"] = "rejected" if EXCLUSIVE_MSG in str(e.orig) else f"other error: {str(e.orig)[:120]}"
            await t2.rollback()
    finally:
        await s1.close()
        await s2.close()
    legacy, roles = await _state(uid)
    out["final"] = (legacy, roles)
    out["consistent"] = (legacy == "SAP_ADMIN" and set(roles) <= {"SAP_ADMIN"}) or (legacy != "SAP_ADMIN" and "SAP_ADMIN" not in roles)
    return out


async def t_concurrent_conflicting_grants_cannot_both_commit_deterministic_race():
    for first in ("sap", "other", "sap", "other"):
        r = await _race_once(first)
        assert r["t2_blocked_while_t1_uncommitted"], f"{first}: the second transaction's check must WAIT for the first to commit: {r}"
        assert r["t2_result"] == "rejected", f"{first}: the second grant must be rejected, got {r['t2_result']}: {r}"
        assert r["consistent"], f"{first}: final state must satisfy the invariant: {r}"


async def t_concurrent_conflicting_commits_never_leave_an_inconsistent_state_unsynchronized_commits():
    outcomes = []
    for i in range(12):
        uid = await _make(f"cc{i}", "FACULTY")
        s1, s2 = AsyncSessionLocal(), AsyncSessionLocal()
        try:
            await s1.execute(text("UPDATE ams_users SET role=CAST('SAP_ADMIN' AS ams_user_role) WHERE id=:u"), {"u": uid})
            await _assign(s1, uid, "SAP_ADMIN")
            await _assign(s2, uid, "HOD")
            res = await asyncio.gather(s1.commit(), s2.commit(), return_exceptions=True)
        finally:
            await s1.close(); await s2.close()
        legacy, roles = await _state(uid)
        ok = (legacy == "SAP_ADMIN" and set(roles) <= {"SAP_ADMIN"}) or (legacy != "SAP_ADMIN" and "SAP_ADMIN" not in roles)
        failures = [r for r in res if isinstance(r, Exception)]
        assert ok, f"iteration {i}: inconsistent final state {(legacy, roles)}"
        assert len(failures) == 1, f"iteration {i}: exactly one of the two commits must fail, got {len(failures)}: {res}"
        assert all(isinstance(f, IntegrityError) and EXCLUSIVE_MSG in str(f.orig) for f in failures), failures
        outcomes.append("sap" if legacy == "SAP_ADMIN" else "other")
    print(f"      (12 unsynchronized races: {outcomes.count('sap')} won by the SAP grant, {outcomes.count('other')} by the other role)")


# ═══ 3. SAP_FINANCE (0061): single holder, exclusivity, replacement, upgrade / failed-chain rollback / downgrade protection ═══

FIN_MSG = "SAP_FINANCE is exclusive"
PRE = "0060_sap_phase3_reconciliation"
HEAD = H.alembic_head()                    # the real head: later, non-SAP migrations may follow the last SAP revision (0065)


def _alembic(*args, **env) -> subprocess.CompletedProcess:
    e = {**os.environ, "SMTP_USER": "", "SMTP_PASSWORD": "", **env}
    return subprocess.run([sys.executable, "-m", "alembic", *args], capture_output=True, text=True, env=e, timeout=600)


async def _rev() -> str:
    async with AsyncSessionLocal() as s:
        return (await s.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()


async def _labels() -> list[str]:
    async with AsyncSessionLocal() as s:
        return list((await s.execute(text("SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid=e.enumtypid WHERE t.typname='ams_user_role' ORDER BY e.enumsortorder"))).scalars().all())


async def _single_holder_def() -> str:
    async with AsyncSessionLocal() as s:
        return (await s.execute(text("SELECT indexdef FROM pg_indexes WHERE indexname='uq_user_role_assignment_single_holder'"))).scalar_one()


async def _expect_message(work, message: str) -> None:
    async with AsyncSessionLocal() as s:
        try:
            await work(s)
            await s.commit()
        except IntegrityError as e:
            await s.rollback()
            assert message in str(e.orig), f"rejected, but not with {message!r}: {str(e.orig)[:200]}"
            return
    raise AssertionError(f"the database accepted a state that violates: {message}")


async def _drop_finance_holders() -> None:
    async with AsyncSessionLocal() as s:
        await s.execute(text("DELETE FROM ams_user_role_assignments WHERE role::text = 'SAP_FINANCE' AND user_id IN (SELECT id FROM ams_users WHERE email LIKE :p)"), {"p": f"{_PFX}%"})
        await s.execute(text("UPDATE ams_users SET role = CAST('FACULTY' AS ams_user_role) WHERE role::text = 'SAP_FINANCE' AND email LIKE :p"), {"p": f"{_PFX}%"})
        await s.commit()


async def t_disposable_database_at_the_migration_head():
    u = urlparse(str(settings.DATABASE_URL))
    assert u.path.lstrip("/") == H.TEST_DB and H.TEST_DB.startswith("ams_sap_test_") and u.path.lstrip("/") != "ams_db"
    assert all(a[4][0] in ("127.0.0.1", "::1") for a in socket.getaddrinfo(u.hostname, u.port)), "not a loopback database"
    assert os.environ["DATABASE_URL"] == str(settings.DATABASE_URL), "alembic subprocesses must inherit the disposable URL"
    assert await _rev() == HEAD, await _rev()


async def t_finance_holds_exactly_one_account_in_the_database():
    await _drop_finance_holders()
    a = await _make("fin1", "SAP_FINANCE", "SAP_FINANCE")
    assert await _state(a) == ("SAP_FINANCE", ["SAP_FINANCE"])
    b = await _make("fin2", "FACULTY", "FACULTY")
    async with AsyncSessionLocal() as s:
        try:
            await s.execute(text("DELETE FROM ams_user_role_assignments WHERE user_id=:u"), {"u": b})
            await s.execute(text("UPDATE ams_users SET role = CAST('SAP_FINANCE' AS ams_user_role) WHERE id=:u"), {"u": b})
            await _assign(s, b, "SAP_FINANCE")
            await s.commit()
        except IntegrityError as e:
            await s.rollback()
            assert "uq_user_role_assignment_single_holder" in str(e.orig), str(e.orig)[:200]
        else:
            raise AssertionError("a SECOND Finance holder was accepted")
    assert await _state(b) == ("FACULTY", ["FACULTY"]), "the failed attempt left nothing behind"
    # the single-holder index does not apply to SAP_ADMIN (still multi-holder)
    ids = [await _make(f"adm{i}", "SAP_ADMIN", "SAP_ADMIN") for i in range(2)]
    for i in ids:
        assert await _state(i) == ("SAP_ADMIN", ["SAP_ADMIN"])


async def t_finance_and_other_privileged_roles_are_exclusive_in_both_directions():
    await _drop_finance_holders()
    f = await _make("exf", "SAP_FINANCE", "SAP_FINANCE")
    await _expect_message(lambda s: _assign(s, f, "HOD"), FIN_MSG)                       # another role onto the Finance user
    await _expect_message(lambda s: _assign(s, f, "SAP_ADMIN"), "exclusive")             # the other exclusive role onto the Finance user
    await _drop_finance_holders()                                                        # (no holder now, so the exclusivity trigger - not the single-holder index - must answer)
    other = await _make("exo", "FACULTY", "FACULTY")
    await _expect_message(lambda s: _assign(s, other, "SAP_FINANCE"), FIN_MSG)           # Finance onto a user holding another role
    adm = await _make("exa", "SAP_ADMIN", "SAP_ADMIN")
    await _expect_message(lambda s: _assign(s, adm, "SAP_FINANCE"), "exclusive")         # Finance onto a SAP administrator
    async def legacy(s):
        await s.execute(text("UPDATE ams_users SET role = CAST('SAP_FINANCE' AS ams_user_role) WHERE id=:u"), {"u": other})
    await _expect_message(legacy, FIN_MSG)                                               # legacy role without the matching exclusive assignment set
    assert await _state(adm) == ("SAP_ADMIN", ["SAP_ADMIN"]) and await _state(other) == ("FACULTY", ["FACULTY"])


async def t_replacement_into_and_out_of_finance_is_one_transaction():
    await _drop_finance_holders()
    u = await _make("rep", "FACULTY", "FACULTY")

    async def to_finance(s):
        await s.execute(text("DELETE FROM ams_user_role_assignments WHERE user_id=:u"), {"u": u})
        await s.execute(text("UPDATE ams_users SET role = CAST('SAP_FINANCE' AS ams_user_role) WHERE id=:u"), {"u": u})
        await _assign(s, u, "SAP_FINANCE")

    async def from_finance(s):
        await _assign(s, u, "FACULTY")                                                   # any statement order: the check is deferred to commit
        await s.execute(text("UPDATE ams_users SET role = CAST('FACULTY' AS ams_user_role) WHERE id=:u"), {"u": u})
        await s.execute(text("DELETE FROM ams_user_role_assignments WHERE user_id=:u AND role::text = 'SAP_FINANCE'"), {"u": u})
    await _expect_ok(to_finance)
    assert await _state(u) == ("SAP_FINANCE", ["SAP_FINANCE"])
    await _expect_ok(from_finance)
    assert await _state(u) == ("FACULTY", ["FACULTY"])


async def t_upgrade_from_the_pre_0061_schema_keeps_existing_sap_admins():
    await _drop_finance_holders()
    adm = await _make("keep", "SAP_ADMIN", "SAP_ADMIN")
    await H.engine.dispose()
    r = _alembic("downgrade", PRE)
    assert r.returncode == 0, (r.stdout + r.stderr)[-600:]
    await H.engine.dispose()
    assert await _rev() == PRE
    assert await _labels() == ORIGINAL_LABELS + ["SAP_ADMIN"], "pre-0061 enum"
    assert await _single_holder_def() == EXPECTED_SINGLE_HOLDER_DEF, "the pre-0061 single-holder index is restored byte-for-byte"
    assert await _state(adm) == ("SAP_ADMIN", ["SAP_ADMIN"]), "the SAP administrator survives the downgrade"
    r = _alembic("upgrade", "head")
    assert r.returncode == 0, (r.stdout + r.stderr)[-600:]
    await H.engine.dispose()
    assert await _rev() == HEAD
    assert await _labels() == HEAD_LABELS
    assert await _state(adm) == ("SAP_ADMIN", ["SAP_ADMIN"]), "the SAP administrator survives the Finance role migration"
    async with AsyncSessionLocal() as s:
        assert (await s.execute(text("SELECT count(*) FROM ams_roles WHERE code = 'SAP_FINANCE'"))).scalar_one() == 1
    await _expect_message(lambda s: _assign(s, adm, "HOD"), "exclusive")                 # SAP_ADMIN exclusivity still enforced after the round trip


async def t_a_failed_migration_chain_rolls_back_as_a_whole():
    await H.engine.dispose()
    assert _alembic("downgrade", PRE).returncode == 0
    await H.engine.dispose()
    async with AsyncSessionLocal() as s:                                                 # a deliberate blocker for 0062 (it adds this column)
        await s.execute(text("ALTER TABLE ams_sap_payments ADD COLUMN gateway_order_ref varchar(64)"))
        await s.commit()
    try:
        r = _alembic("upgrade", "head")
        assert r.returncode != 0 and "gateway_order_ref" in (r.stdout + r.stderr), (r.stdout + r.stderr)[-500:]
        await H.engine.dispose()
        assert await _rev() == PRE, "the chain 0061..0065 was rolled back as a whole"
        assert await _labels() == ORIGINAL_LABELS + ["SAP_ADMIN"], "0061's enum rebuild was rolled back with it"
        assert await _single_holder_def() == EXPECTED_SINGLE_HOLDER_DEF
    finally:
        async with AsyncSessionLocal() as s:
            await s.execute(text("ALTER TABLE ams_sap_payments DROP COLUMN IF EXISTS gateway_order_ref"))
            await s.commit()
    r = _alembic("upgrade", "head")
    assert r.returncode == 0, (r.stdout + r.stderr)[-600:]
    await H.engine.dispose()
    assert await _rev() == HEAD and await _labels() == HEAD_LABELS


async def t_downgrade_is_refused_while_a_finance_holder_exists_and_nothing_changes():
    await _drop_finance_holders()
    f = await _make("hold", "SAP_FINANCE", "SAP_FINANCE")
    await H.engine.dispose()
    for env in ({}, {"SAP_ALLOW_DESTRUCTIVE_DOWNGRADE": "1"}):                           # the override cannot guess a replacement role either
        r = _alembic("downgrade", PRE, **env)
        text_out = r.stdout + r.stderr
        assert r.returncode != 0 and "Refusing to downgrade" in text_out and "SAP_FINANCE" in text_out, text_out[-500:]
        await H.engine.dispose()
        assert await _rev() == HEAD and await _labels() == HEAD_LABELS
        assert await _state(f) == ("SAP_FINANCE", ["SAP_FINANCE"])
    await _drop_finance_holders()


# ═══ runner ═════════════════════════════════════════════════════════════════

TESTS = [
    ("enum: 14 original labels in order + SAP_ADMIN + SAP_FINANCE", t_enum_has_the_14_original_labels_in_order_plus_sap_admin_and_sap_finance),
    ("enum: used by exactly the two role columns", t_enum_is_used_by_exactly_the_two_role_columns),
    ("index: single-holder definition = the pre-migration capture + SAP_FINANCE, excludes SAP_ADMIN", t_single_holder_index_is_the_pre_migration_capture_plus_sap_finance_and_excludes_sap_admin),
    ("index: the other role-assignment indexes unchanged", t_the_other_role_assignment_indexes_are_unchanged),
    ("ams_roles: SAP_ADMIN and SAP_FINANCE master rows once; the 14 others remain", t_role_master_rows_exist_once_and_the_14_others_remain),
    ("refresh tokens: scope column + check constraint; existing rows NULL", t_refresh_scope_column_and_check_constraint),
    ("refresh tokens: NULL and 'sap' accepted; other values rejected", t_refresh_scope_values_are_enforced),
    ("guard: functions + 2 deferred constraint triggers cover INSERT/UPDATE/DELETE", t_guard_functions_and_triggers_are_defined_deferred_and_cover_insert_update_delete),
    ("multiple SAP administrators are permitted", t_multiple_sap_administrators_are_permitted),
    ("other single-holder roles still allow only one holder", t_existing_single_holder_roles_still_allow_only_one_holder),
    ("direct SQL: SAP_ADMIN assignment to a user with another role -> rejected", t_grant_sap_admin_assignment_to_a_user_holding_another_role_is_rejected),
    ("direct SQL: another role to an SAP admin -> rejected", t_grant_another_role_to_an_sap_admin_is_rejected),
    ("direct SQL: legacy role -> SAP_ADMIN with other assignments -> rejected", t_set_the_legacy_role_to_sap_admin_on_a_user_with_other_assignments_is_rejected),
    ("direct SQL: SAP admin's legacy role changed, assignment remains -> rejected", t_change_an_sap_admins_legacy_role_while_its_assignment_remains_is_rejected),
    ("direct SQL: assignment role UPDATE to SAP_ADMIN -> rejected", t_update_an_assignments_role_to_sap_admin_is_rejected),
    ("direct SQL: new user with legacy SAP_ADMIN + other assignment -> rejected, rolled back", t_inserting_a_user_with_a_legacy_sap_admin_role_and_another_assignment_is_rejected),
    ("direct SQL: moving an assignment onto an SAP admin -> rejected", t_moving_an_assignment_onto_an_sap_admin_is_rejected),
    ("self-heal state (legacy SAP_ADMIN, no assignment) allowed; extra role rejected", t_a_legacy_sap_admin_with_no_assignment_row_is_allowed_but_then_cannot_gain_another_role),
    ("consistent SAP admin creation in one transaction is allowed", t_consistent_creation_of_an_sap_admin_in_one_transaction_is_allowed),
    ("replace SAP_ADMIN <-> another role in one transaction, any statement order", t_replace_sap_admin_with_another_role_in_one_transaction_is_allowed_in_any_statement_order),
    ("deferral: checked at commit; SET CONSTRAINTS IMMEDIATE checks early", t_the_check_is_deferred_until_commit_but_set_constraints_immediate_runs_it_early),
    ("deletes of assignments/users are allowed and cascade cleanly", t_deleting_assignments_and_users_is_allowed_and_cascades_cleanly),
    ("race: conflicting grants cannot both commit (deterministic, 4 orderings)", t_concurrent_conflicting_grants_cannot_both_commit_deterministic_race),
    ("race: 12 unsynchronized concurrent commit pairs leave a consistent state", t_concurrent_conflicting_commits_never_leave_an_inconsistent_state_unsynchronized_commits),
    ("SAP_FINANCE: disposable loopback database at the migration head", t_disposable_database_at_the_migration_head),
    ("SAP_FINANCE: exactly one holder in the database; SAP_ADMIN stays multi-holder", t_finance_holds_exactly_one_account_in_the_database),
    ("SAP_FINANCE: exclusive with other privileged roles in both directions (direct SQL)", t_finance_and_other_privileged_roles_are_exclusive_in_both_directions),
    ("SAP_FINANCE: replacement into and out of Finance in one transaction", t_replacement_into_and_out_of_finance_is_one_transaction),
    ("upgrade from the pre-0061 schema keeps existing SAP_ADMIN accounts", t_upgrade_from_the_pre_0061_schema_keeps_existing_sap_admins),
    ("a failed migration chain rolls back as a whole (enum rebuild included)", t_a_failed_migration_chain_rolls_back_as_a_whole),
    ("downgrade refused while a Finance holder exists (override or not); nothing changes", t_downgrade_is_refused_while_a_finance_holder_exists_and_nothing_changes),
]


async def _mutation_proof() -> bool:
    """Replace the guard function WITHOUT its advisory lock, run the deterministic race, expect the invariant to BREAK,
    then restore the original function and verify it byte-for-byte."""
    async with AsyncSessionLocal() as s:
        orig_src = (await s.execute(text("SELECT prosrc FROM pg_proc WHERE proname='ams_sap_admin_exclusive_check'"))).scalar_one()
    assert "pg_advisory_xact_lock" in orig_src
    mutated = "\n".join(l for l in orig_src.splitlines() if "pg_advisory_xact_lock" not in l)
    assert mutated != orig_src

    def create(src: str) -> str:
        return f"CREATE OR REPLACE FUNCTION ams_sap_admin_exclusive_check(p_user uuid) RETURNS void LANGUAGE plpgsql AS $mut${src}$mut$"

    broken = False
    try:
        async with AsyncSessionLocal() as s:
            await s.execute(text(create(mutated)))
            await s.commit()
        r = await _race_once("sap")
        print(f"      mutated (no advisory lock) race result: {r}")
        broken = (r["t2_result"] == "passed") and not r["consistent"]
        if r["t2_result"] == "passed":
            # clean the deliberately corrupted user in ONE transaction (the user's deletion makes the final state valid)
            async with AsyncSessionLocal() as s:
                await s.execute(text("DELETE FROM ams_user_role_assignments WHERE user_id=:u"), {"u": r["uid"]})
                await s.execute(text("DELETE FROM ams_users WHERE id=:u"), {"u": r["uid"]})
                await s.commit()
    finally:
        async with AsyncSessionLocal() as s:
            await s.execute(text(create(orig_src)))
            await s.commit()
    async with AsyncSessionLocal() as s:
        restored = (await s.execute(text("SELECT prosrc FROM pg_proc WHERE proname='ams_sap_admin_exclusive_check'"))).scalar_one()
    assert restored == orig_src, "the original guard function must be restored exactly"
    print("      original guard function restored byte-for-byte")
    return broken


async def main() -> int:
    url = make_url(str(settings.DATABASE_URL))
    assert url.database == H.TEST_DB and url.database.startswith("ams_sap_test_") and url.database != "ams_db", f"refusing to run against {url.database}"
    await H.verify_connection()
    mutate = "--mutate-lock" in sys.argv
    print(f"SAP role migrations 0052 / 0061 verification — database {url.database}, tag {_TAG}{' (mutation proof)' if mutate else ''}")
    try:
        if mutate:
            ok = await _mutation_proof()
            RESULTS.record("mutation proof: WITHOUT the advisory lock the race lets both transactions pass and breaks the invariant", ok,
                           "the mutated guard did not break the invariant — the lock is not what protects it")
        else:
            for name, fn in TESTS:
                await _run(name, fn)
    finally:
        await _teardown()
        async with AsyncSessionLocal() as s:
            left = (await s.execute(text("SELECT count(*) FROM ams_users WHERE email LIKE :p"), {"p": f"{_PFX}%"})).scalar_one()
        print(f"cleanup: {left} leftover {_PFX} users")
        try:
            await H.engine.dispose()
            await H.drop_test_database()
            print("disposable database dropped:", H.TEST_DB)
        except Exception as exc:  # noqa: BLE001
            print("could not drop the disposable database now (the exit hook will retry):", type(exc).__name__)
    print(f"\n{len(RESULTS.passed)} passed, {len(RESULTS.failed)} failed")
    for n, d in RESULTS.failed:
        print(f"  FAILED: {n} — {d}")
    return 1 if RESULTS.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
