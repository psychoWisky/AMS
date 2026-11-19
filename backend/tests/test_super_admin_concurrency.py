"""SAP Phase 1 (Security Spine), Checkpoint C correction — Super Admin concurrency protocol.

Verifies the locking protocol in `app/core/super_admin_guard.py` used by `replace_user_role` (and joined by `update_user` and
`remove_user_role` for the operations that can reduce Super Admins):
  lock ACTOR + TARGET in ascending user-id order with FOR NO KEY UPDATE -> re-verify the actor still holds an active
  SUPER_ADMIN assignment -> re-read the target and evaluate preconditions + the last-Super-Admin count -> change state.

Interleavings are made DETERMINISTIC wherever practical: a controlling transaction (`_hold`) takes the row locks and makes (or
withholds) a change while the HTTP request is started; the test asserts the request is genuinely BLOCKED (and that PostgreSQL
reports a backend waiting on a lock), then commits the controlling transaction and checks what the request does with the
now-stale state. Free-running `asyncio.gather` races are used only as a supplement, never as the only evidence.

Runs against the local development database in `.env` (never production), with synthetic `zztest_sapex_` users only. The real
Super Admin account is never a target; it acts only in the guard-wiring test, as the (unchanged) caller.

Run with:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_super_admin_concurrency
"""
import asyncio
import sys
import uuid

import httpx
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError

import tests.test_sap_role_exclusivity as t
from app.api.v1.endpoints import auth as auth_endpoints
from app.core.role_exclusivity import lock_and_get_held_roles
import app.core.super_admin_guard as g
from app.api.v1.endpoints import students as students_endpoints
from app.core.super_admin_guard import SUPER_ADMIN_SET_LOCK_KEY, active_super_admin_clause, lock_users_in_order
from app.db.base import AsyncSessionLocal
from app.models.audit import AuditLog
from app.models.user import RefreshToken, User, UserRole, UserRoleAssignment

SA, SAP, FAC, LIB = UserRole.SUPER_ADMIN, UserRole.SAP_ADMIN, UserRole.FACULTY, UserRole.LIBRARIAN
RESULTS = t.RESULTS
STU = UserRole.STUDENT
LOCKMODE_ACTION = "zz_lockmode_probe"


# ── helpers ───────────────────────────────────────────────────────────────

async def _remove_role(uid, role: UserRole, token: str) -> httpx.Response:
    return await t._call("DELETE", f"/auth/users/{uid}/roles/{role.value}", token)


async def _revoke_super_admin(hold, uid) -> None:
    """Inside the controlling transaction `hold`: revoke `uid`'s Super Admin authority exactly as remove_user_role does for a
    layered account — remove the SUPER_ADMIN assignment, keep another assignment, re-point the legacy role."""
    await hold.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id == uid, UserRoleAssignment.role == SA))
    hold.add(UserRoleAssignment(user_id=uid, role=LIB, department_id=None))
    await hold.flush()
    await hold.execute(update(User).where(User.id == uid).values(role=LIB))


async def _hold(ids) -> "AsyncSession":  # noqa: F821
    """Open a transaction that holds FOR NO KEY UPDATE on the given user rows (ascending order). Caller commits/closes."""
    s = AsyncSessionLocal()
    for i in sorted(set(ids)):
        await s.execute(select(User.id).where(User.id == i).with_for_update(key_share=True))
    return s


async def _lock_waiters() -> int:
    async with AsyncSessionLocal() as db:
        return (await db.execute(text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
        ))).scalar_one()


async def _assert_blocked(*tasks) -> None:
    await asyncio.sleep(0.8)
    assert all(not tk.done() for tk in tasks), "the request(s) must be BLOCKED on the held row locks"
    assert await _lock_waiters() >= 1, "PostgreSQL must report a backend waiting on a lock"


def _all_responses(results) -> list[httpx.Response]:
    bad = [r for r in results if not isinstance(r, httpx.Response)]
    assert not bad, f"a request failed with an exception instead of an HTTP response (deadlock-style failure): {bad[:2]!r}"
    five = [r for r in results if r.status_code >= 500]
    assert not five, f"HTTP 5xx: {[(r.status_code, r.text[:120]) for r in five]}"
    return list(results)


async def _active_sa(*uids) -> int:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(func.count(func.distinct(UserRoleAssignment.user_id))).select_from(UserRoleAssignment)
                                 .join(User, User.id == UserRoleAssignment.user_id)
                                 .where(UserRoleAssignment.role == SA, User.is_active == True, UserRoleAssignment.user_id.in_(list(uids))))).scalar_one()  # noqa: E712


async def _pinned_token(uid) -> str:
    """A session like a real login creates: the active role assignment is pinned at creation. (Without it, the first request
    makes `get_current_user` WRITE that pointer, which would collide with the controlling transaction deleting the assignment.)"""
    tok, rt = await t._session_for(uid)
    async with AsyncSessionLocal() as db:
        aid = (await db.execute(select(UserRoleAssignment.id).where(UserRoleAssignment.user_id == uid, UserRoleAssignment.role == SA))).scalar_one()
        await db.execute(update(RefreshToken).where(RefreshToken.id == rt).values(active_role_assignment_id=aid))
        await db.commit()
    return tok


async def _pair(prefix: str, *extra) -> tuple[uuid.UUID, uuid.UUID, str, str]:
    a, b = await t._mk(f"{prefix}a", SA, None, *extra), await t._mk(f"{prefix}b", SA, None, *extra)
    ta, _ = await t._session_for(a)
    tb, _ = await t._session_for(b)
    return a, b, ta, tb


async def _drop_all(prefixes: list[str]) -> None:
    await t._drop(*[k for k in list(t.U) if any(k.startswith(p) for p in prefixes)])


# ═══ 1. stale authority is rejected after the locks (deterministic) ═════════

async def t_actor_assignment_revoked_while_waiting_is_rejected():
    s1 = await t._mk("a1", SA)
    f = await t._mk("a1f", FAC, t.S["D1"])
    tok = await _pinned_token(s1)
    _, sap_sess = await t._session_for(f, "sap")
    hold = await _hold([s1, f])
    await _revoke_super_admin(hold, s1)
    task = asyncio.create_task(t._replace(f, FAC, SAP, token=tok))
    await _assert_blocked(task)
    await hold.commit(); await hold.close()
    r = await task
    assert r.status_code == 403 and "no longer in effect" in r.json()["detail"], (r.status_code, r.text)
    assert await t._state(f) == ("faculty", [("faculty", str(t.S["D1"].id))]), "the target must be untouched"
    assert await t._audit(f) == [] and await t._sessions(f) == [("sap", False)], "no audit record, no session revoked"


async def t_actor_deactivated_while_waiting_is_rejected():
    s1 = await t._mk("a2", SA)
    f = await t._mk("a2f", FAC, t.S["D1"])
    tok = await _pinned_token(s1)
    hold = await _hold([s1, f])
    await hold.execute(update(User).where(User.id == s1).values(is_active=False))
    task = asyncio.create_task(t._replace(f, FAC, SAP, token=tok))
    await _assert_blocked(task)
    await hold.commit(); await hold.close()
    r = await task
    assert r.status_code == 403, (r.status_code, r.text)
    assert (await t._state(f))[0] == "faculty" and await t._audit(f) == []


async def t_target_roles_changed_while_waiting_are_rechecked_after_the_locks():
    s1 = await t._mk("a3", SA)
    f = await t._mk("a3f", FAC, t.S["D1"])
    tok = await _pinned_token(s1)
    hold = await _hold([s1, f])
    hold.add(UserRoleAssignment(user_id=f, role=UserRole.HOD, department_id=t.S["D1"].id))
    await hold.flush()
    task = asyncio.create_task(t._replace(f, FAC, SAP, token=tok))
    await _assert_blocked(task)
    await hold.commit(); await hold.close()
    r = await task
    assert r.status_code == 409 and "requires it to hold only faculty" in r.json()["detail"], (r.status_code, r.text)
    assert await t._state(f) == ("faculty", sorted([("faculty", str(t.S["D1"].id)), ("hod", str(t.S["D1"].id))])), "stale precondition must not be acted on"


async def t_stale_authority_is_also_rejected_by_update_user_and_remove_user_role():
    s1 = await t._mk("a4", SA)
    f = await t._mk("a4f", FAC, t.S["D1"], (UserRole.HOD, t.S["D1"]))
    tok = await _pinned_token(s1)
    hold = await _hold([s1, f])
    await _revoke_super_admin(hold, s1)
    tasks = [asyncio.create_task(t._patch(f, {"is_active": False}, token=tok))]
    await _assert_blocked(*tasks)
    await hold.commit(); await hold.close()
    r = await tasks[0]
    assert r.status_code == 403, (r.status_code, r.text)
    async with AsyncSessionLocal() as db:
        assert (await db.execute(select(User.is_active).where(User.id == f))).scalar_one() is True, "the deactivation must not have happened"
    # remove_user_role of a Super Admin assignment: same protocol
    b = await t._mk("a4b", SA, None, (LIB, None))      # a layered Super Admin (the only state in which an SA assignment is removable)
    a = await t._mk("a4c", SA)
    tok_a = await _pinned_token(a)
    hold = await _hold([a, b])
    await _revoke_super_admin(hold, a)
    task = asyncio.create_task(_remove_role(b, SA, tok_a))
    await _assert_blocked(task)
    await hold.commit(); await hold.close()
    r = await task
    assert r.status_code == 403, (r.status_code, r.text)
    assert (await t._state(b))[1] == sorted([("librarian", None), ("super_admin", None)]), "the target's Super Admin assignment must still exist"


# ═══ 2. mutual replacements ═════════════════════════════════════════════════

async def t_mutual_replacement_deterministic_one_wins_one_gets_a_clean_403():
    for i in range(3):
        a, b, ta, tb = await _pair(f"m{i}")
        hold = await _hold([a, b])                                   # both requests will queue behind this transaction
        t1 = asyncio.create_task(t._replace(b, SA, SAP, token=ta))   # actor A replaces B
        t2 = asyncio.create_task(t._replace(a, SA, SAP, token=tb))   # actor B replaces A
        await _assert_blocked(t1, t2)
        await hold.commit(); await hold.close()
        rs = _all_responses(await asyncio.gather(t1, t2, return_exceptions=True))
        assert sorted(r.status_code for r in rs) == [200, 403], [(r.status_code, r.text[:110]) for r in rs]
        loser = next(r for r in rs if r.status_code == 403)
        assert "no longer in effect" in loser.json()["detail"], loser.text
        assert await _active_sa(a, b) == 1, "exactly one of the two administrators must still be a Super Admin"
        winner_target = b if rs[0].status_code == 200 else a
        loser_target = a if winner_target == b else b
        assert len(await t._audit(winner_target)) == 1 and await t._audit(loser_target) == [], "one audit record, for the successful replacement only"
        assert (await t._state(winner_target))[0] == "sap_admin" and (await t._state(loser_target))[0] == "super_admin"


async def t_mutual_replacement_free_running_never_deadlocks():
    for i in range(8):
        a, b, ta, tb = await _pair(f"f{i}")
        rs = _all_responses(await asyncio.gather(t._replace(b, SA, SAP, token=ta), t._replace(a, SA, SAP, token=tb), return_exceptions=True))
        assert sorted(r.status_code for r in rs) == [200, 403], [(r.status_code, r.text[:110]) for r in rs]
        assert await _active_sa(a, b) == 1


async def t_mutual_deactivation_via_update_user_serializes_too():
    for i in range(3):
        a, b, ta, tb = await _pair(f"d{i}")
        if i == 0:   # deterministic variant
            hold = await _hold([a, b])
            t1 = asyncio.create_task(t._patch(b, {"is_active": False}, token=ta))
            t2 = asyncio.create_task(t._patch(a, {"is_active": False}, token=tb))
            await _assert_blocked(t1, t2)
            await hold.commit(); await hold.close()
            rs = _all_responses(await asyncio.gather(t1, t2, return_exceptions=True))
        else:
            rs = _all_responses(await asyncio.gather(t._patch(b, {"is_active": False}, token=ta), t._patch(a, {"is_active": False}, token=tb), return_exceptions=True))
        assert sorted(r.status_code for r in rs) == [200, 403], [(r.status_code, r.text[:110]) for r in rs]
        assert await _active_sa(a, b) == 1, "one of the two must remain an active Super Admin"


async def t_mutual_removal_of_super_admin_assignments_serializes_too():
    for i in range(3):
        a, b, ta, tb = await _pair(f"r{i}", (LIB, None))    # layered Super Admins: the only state in which an SA assignment can be removed
        if i == 0:
            hold = await _hold([a, b])
            t1 = asyncio.create_task(_remove_role(b, SA, ta))
            t2 = asyncio.create_task(_remove_role(a, SA, tb))
            await _assert_blocked(t1, t2)
            await hold.commit(); await hold.close()
            rs = _all_responses(await asyncio.gather(t1, t2, return_exceptions=True))
        else:
            rs = _all_responses(await asyncio.gather(_remove_role(b, SA, ta), _remove_role(a, SA, tb), return_exceptions=True))
        assert sorted(r.status_code for r in rs) == [200, 403], [(r.status_code, r.text[:110]) for r in rs]
        async with AsyncSessionLocal() as db:
            n = (await db.execute(select(func.count()).select_from(UserRoleAssignment).where(UserRoleAssignment.user_id.in_([a, b]), UserRoleAssignment.role == SA))).scalar_one()
        assert n == 1, "exactly one Super Admin assignment must remain"


# ═══ 3. add_user_role between Super Admins ═════════════════════════════════

async def t_concurrent_add_user_role_between_super_admins_has_no_deadlock_500():
    for i in range(4):
        a, b, ta, tb = await _pair(f"p{i}")
        t1 = await t._mk(f"p{i}x", FAC, t.S["D1"])
        t2 = await t._mk(f"p{i}y", FAC, t.S["D1"])
        rs = _all_responses(await asyncio.gather(
            t._add_role(b, LIB, token=ta),      # A -> B: refused (a Super Admin is exclusive)
            t._add_role(a, LIB, token=tb),      # B -> A: refused
            t._add_role(t1, LIB, token=ta),     # A -> an ordinary user: succeeds (assigned_by = A, a row another request has locked as ITS target)
            t._add_role(t2, LIB, token=tb),     # B -> an ordinary user: succeeds
            return_exceptions=True))
        assert [r.status_code for r in rs] == [409, 409, 201, 201], [(r.status_code, r.text[:100]) for r in rs]
        assert (await t._state(a))[0] == "super_admin" and (await t._state(b))[0] == "super_admin"


# ═══ 4. the last-Super-Admin guard is wired, race-safe and defensive ═══════

async def t_last_super_admin_guard_rejects_when_the_count_reports_none_and_changes_nothing():
    target = await t._mk("g1", SA)
    _, sap_sess = await t._session_for(target, "sap")
    original = auth_endpoints.count_other_active_super_admins
    calls = []

    async def none_remain(db, exclude_user_id):
        calls.append(exclude_user_id)
        return 0
    auth_endpoints.count_other_active_super_admins = none_remain
    try:
        r = await t._replace(target, SA, SAP)
        assert r.status_code == 400 and "at least one active Super Admin must remain" in r.json()["detail"], (r.status_code, r.text)
        assert calls == [target], "the guard is consulted exactly once, for the target"
        assert await t._state(target) == ("super_admin", [("super_admin", None)]) and await t._audit(target) == [], "a refused replacement changes nothing"
        # transitions that do not remove a Super Admin never consult the guard
        other = await t._mk("g1o", SAP)
        r = await t._replace(other, SAP, LIB)
        assert r.status_code == 200 and calls == [target], (r.status_code, calls)
    finally:
        auth_endpoints.count_other_active_super_admins = original
    assert (await t._replace(target, SA, SAP)).status_code == 200, "with the real count the same request succeeds (the acting Super Admin remains)"


async def t_the_real_guard_counts_the_locked_verified_actor_and_excludes_only_the_target():
    from app.core.super_admin_guard import count_other_active_super_admins
    a = await t._mk("g2a", SA)
    b = await t._mk("g2b", SA)
    async with AsyncSessionLocal() as db:
        total = (await db.execute(select(func.count(User.id)).where(active_super_admin_clause()))).scalar_one()
        assert await count_other_active_super_admins(db, a) == total - 1
        assert t.S["admin_id"] in (await db.execute(select(UserRoleAssignment.user_id).where(UserRoleAssignment.role == SA))).scalars().all()
    await t._replace(b, SA, SAP)
    async with AsyncSessionLocal() as db:
        assert await count_other_active_super_admins(db, a) == total - 2, "a converted Super Admin no longer counts"


# ═══ 5. lock mode: foreign-key checks must not block on the protocol's locks ═

async def t_no_key_update_locks_do_not_block_foreign_key_inserts_but_for_update_would():
    x = await t._mk("l1", SA)
    y = await t._mk("l1y", FAC, t.S["D1"])

    async def fk_insert(user_id) -> None:
        async with AsyncSessionLocal() as db:
            db.add(AuditLog(user_id=user_id, action=LOCKMODE_ACTION, entity_type="user", entity_id=str(user_id)))      # FK -> ams_users(id)
            await db.commit()

    # (a) the app's own helpers take FOR NO KEY UPDATE: a concurrent FK insert referencing the locked row proceeds
    async with AsyncSessionLocal() as holder:
        await lock_and_get_held_roles(holder, x)
        await asyncio.wait_for(fk_insert(x), timeout=3)
        await lock_users_in_order(holder, x, y)
        await asyncio.wait_for(fk_insert(y), timeout=3)
        await holder.rollback()
    # (b) CONTROL: a plain FOR UPDATE lock on the same row DOES block the same insert (this was the deadlock's mechanism)
    async with AsyncSessionLocal() as holder:
        await holder.execute(select(User.id).where(User.id == x).with_for_update())
        blocked = asyncio.create_task(fk_insert(x))
        await asyncio.sleep(1.5)
        assert not blocked.done(), "control failed: FOR UPDATE should block a foreign-key insert on the locked row"
        await holder.rollback()                       # release; the insert then completes normally
        await asyncio.wait_for(blocked, timeout=10)


# ═══ 6. existing behaviour intact ═══════════════════════════════════════════

async def t_ordinary_update_user_and_remove_user_role_behaviour_is_unchanged():
    u = await t._mk("e1", FAC, t.S["D1"], (UserRole.HOD, t.S["D1"]))
    assert (await t._patch(u, {"is_active": False})).status_code == 200
    assert (await t._patch(u, {"is_active": True})).status_code == 200
    assert (await t._patch(u, {"mobile": "9876500009"})).status_code == 200
    r = await _remove_role(u, UserRole.HOD, t.TOK["super"])
    assert r.status_code == 200 and sorted(r.json()["assigned_roles"]) == ["faculty"], (r.status_code, r.text)
    r = await _remove_role(u, FAC, t.TOK["super"])
    assert r.status_code == 400 and "only assigned role" in r.json()["detail"], (r.status_code, r.text)
    # a Super Admin cannot remove or demote the last one, and an ordinary SA-assignment removal is still refused for an only role
    sa = await t._mk("e1sa", SA)
    r = await _remove_role(sa, SA, t.TOK["super"])
    assert r.status_code == 400 and "only assigned role" in r.json()["detail"], (r.status_code, r.text)


# ═══ 7. the shared advisory lock: every Super Admin-reducing path serializes against every other ═══



def _other_in(ids=None):
    """`count_other_active_super_admins` with the universe narrowed to the given user ids (the synthetic users under test). It
    uses the REAL `active_super_admin_clause()` — only the id narrowing is test code — so the 'no other Super Admin remains'
    outcomes can be exercised without touching or even counting the real Super Admin. With ids=None it must equal the real
    helper (tested)."""
    async def other(db, exclude_user_id):
        q = select(func.count(User.id)).where(User.id != exclude_user_id, active_super_admin_clause())
        if ids is not None:
            q = q.where(User.id.in_(list(ids)))
        return (await db.execute(q)).scalar_one()
    return other


class _restricted_universe:
    def __init__(self, *ids):
        self._ids = ids

    def __enter__(self):
        self._saved = (auth_endpoints.count_other_active_super_admins, students_endpoints.count_other_active_super_admins)
        other = _other_in(self._ids)
        auth_endpoints.count_other_active_super_admins = other
        students_endpoints.count_other_active_super_admins = other
        return self

    def __exit__(self, *exc):
        auth_endpoints.count_other_active_super_admins, students_endpoints.count_other_active_super_admins = self._saved


class _Barrier:
    """Pause the FIRST participating request right after it holds every lock of the protocol (inside the actor re-check, which
    every Super Admin-reducing path calls after the advisory + row locks), so a second request can be started while it is
    provably in the critical section."""
    def __init__(self):
        self.entered, self.release, self._first, self._orig = asyncio.Event(), asyncio.Event(), True, g.require_actor_still_super_admin

    async def _hook(self, db, actor_id):
        if self._first:
            self._first = False
            self.entered.set()
            await self.release.wait()
        return await self._orig(db, actor_id)

    def __enter__(self):
        g.require_actor_still_super_admin = self._hook
        return self

    def __exit__(self, *exc):
        g.require_actor_still_super_admin = self._orig


async def _advisory_state() -> dict:
    """Granted / waiting counts of the shared lock key in pg_locks."""
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(text(
            "SELECT granted, count(*) FROM pg_locks WHERE locktype = 'advisory' AND ((classid::bigint << 32) | objid::bigint) = :k GROUP BY granted"
        ), {"k": SUPER_ADMIN_SET_LOCK_KEY})).all()
    return {bool(r[0]): r[1] for r in rows}


async def _serialized(holder, waiter):
    """Run `holder()` until it is inside the critical section, start `waiter()`, prove it is blocked on the SHARED advisory lock,
    then release the holder. Returns (holder_response, waiter_response)."""
    with _Barrier() as b:
        h = asyncio.create_task(holder())
        await asyncio.wait_for(b.entered.wait(), timeout=15)
        w = asyncio.create_task(waiter())
        await asyncio.sleep(0.8)
        try:
            assert not w.done(), "the second request must be BLOCKED while the first is inside the critical section"
            st = await _advisory_state()
            assert st.get(True, 0) >= 1 and st.get(False, 0) >= 1, f"expected the shared key held by one backend and awaited by another, got {st}"
        finally:
            b.release.set()
        rs = await asyncio.gather(h, w, return_exceptions=True)
    _all_responses(rs)
    return rs[0], rs[1]


async def _snap(uid) -> tuple:
    async with AsyncSessionLocal() as db:
        active = (await db.execute(select(User.is_active).where(User.id == uid))).scalar_one()
    return (await t._state(uid), active, await t._sessions(uid), len(await t._audit(uid)))


_PATHS = ("replace", "deactivate", "demote", "remove", "student")


async def _path_target(path: str, key: str) -> uuid.UUID:
    if path == "remove":
        return await t._mk(key, SA, None, (LIB, None))        # layered: the only state in which a Super Admin assignment is removable
    if path == "student":
        return await t._mk(key, SA, None, (STU, None))        # layered: the only way a Super Admin account is reachable through /students
    return await t._mk(key, SA)


def _path_request(path: str, tok: str, target):
    if path == "replace":
        return t._replace(target, SA, SAP, token=tok)
    if path == "deactivate":
        return t._patch(target, {"is_active": False}, token=tok)
    if path == "demote":
        return t._patch(target, {"role": "librarian"}, token=tok)
    if path == "remove":
        return _remove_role(target, SA, tok)
    return t._call("PATCH", f"/students/{target}", tok, json={"is_active": False})


async def t_every_super_admin_reducing_path_serializes_against_every_other_path():
    """5 paths x 5 paths = 25 deterministic pairings. Whichever path is inside the critical section, a request on ANY path
    (including the same one) blocks on the one shared advisory lock, then completes normally once the first finishes."""
    for i, h_path in enumerate(_PATHS):
        for j, w_path in enumerate(_PATHS):
            ha = await t._mk(f"mx{i}{j}ha", SA)
            wa = await t._mk(f"mx{i}{j}wa", SA)
            h_tok, _ = await t._session_for(ha)
            w_tok, _ = await t._session_for(wa)
            h_target = await _path_target(h_path, f"mx{i}{j}ht")
            w_target = await _path_target(w_path, f"mx{i}{j}wt")
            rh, rw = await _serialized(lambda: _path_request(h_path, h_tok, h_target), lambda: _path_request(w_path, w_tok, w_target))
            assert (rh.status_code, rw.status_code) == (200, 200), f"holder={h_path} waiter={w_path}: {(rh.status_code, rh.text[:90], rw.status_code, rw.text[:90])}"


async def t_the_universe_narrowed_count_equals_the_real_helper_when_unrestricted():
    from app.core.super_admin_guard import count_other_active_super_admins
    other = _other_in(None)
    x = await t._mk("eq1", SA)
    async with AsyncSessionLocal() as db:
        assert await other(db, x) == await count_other_active_super_admins(db, x)


async def t_two_super_admins_deactivating_themselves_exactly_one_succeeds():
    a, b = await t._mk("sd_a", SA), await t._mk("sd_b", SA)
    ta, _ = await t._session_for(a)
    tb, _ = await t._session_for(b)
    await t._session_for(b, "sap")
    before_b = await _snap(b)
    with _restricted_universe(a, b):
        rh, rw = await _serialized(lambda: t._patch(a, {"is_active": False}, token=ta), lambda: t._patch(b, {"is_active": False}, token=tb))
    assert rh.status_code == 200, (rh.status_code, rh.text)
    assert rw.status_code == 400 and "at least one active Super Admin must remain" in rw.json()["detail"], (rw.status_code, rw.text)
    assert await _snap(b) == before_b, "the refused request must leave roles, active status, audit and sessions unchanged"
    assert await _active_sa(a, b) == 1 and (await _snap(a))[1] is False


async def t_two_super_admins_demoting_their_legacy_role_are_serialized_and_both_remain_super_admins():
    """Under the single definition (authority = a SUPER_ADMIN assignment), a legacy-role change through update_user that leaves
    the assignment in place does NOT reduce the active Super Admins, so two concurrent self-demotions are serialized by the
    shared lock yet both may succeed — and both are still active Super Admins afterwards. The last Super Admin is still refused
    (tests/test_super_admin_count_semantics.py)."""
    a, b = await t._mk("dm_a", SA), await t._mk("dm_b", SA)
    ta, _ = await t._session_for(a)
    tb, _ = await t._session_for(b)
    await t._session_for(b, "sap")
    with _restricted_universe(a, b):
        rh, rw = await _serialized(lambda: t._patch(a, {"role": "librarian"}, token=ta), lambda: t._patch(b, {"role": "librarian"}, token=tb))
    assert (rh.status_code, rw.status_code) == (200, 200), (rh.status_code, rh.text, rw.status_code, rw.text)
    assert await _active_sa(a, b) == 2, "both keep their SUPER_ADMIN assignment, so both are still active Super Admins"
    assert (await t._state(a))[0] == "librarian" and (await t._state(b))[0] == "librarian"


async def t_self_demotion_racing_with_another_administrator_replacing_that_user():
    # Case A: the self-demotion commits first; the replacement then re-reads the target and is refused as stale (409)
    a, b = await t._mk("rp_a", SA), await t._mk("rp_b", SA)
    ta, _ = await t._session_for(a)
    tb, _ = await t._session_for(b)
    with _restricted_universe(a, b):
        rh, rw = await _serialized(lambda: t._patch(a, {"role": "librarian"}, token=ta), lambda: t._replace(a, SA, SAP, token=tb))
    assert rh.status_code == 200 and rw.status_code == 409 and "requires it to hold only super_admin" in rw.json()["detail"], (rh.status_code, rw.status_code, rw.text)
    assert (await t._state(a))[0] == "librarian" and await t._audit(a) == [] and (await t._state(b))[0] == "super_admin"
    # Case B: the replacement commits first; the self-demotion then finds its actor is no longer a Super Admin (403)
    c, d = await t._mk("rp_c", SA), await t._mk("rp_d", SA)
    tc, _ = await t._session_for(c)
    td, _ = await t._session_for(d)
    with _restricted_universe(c, d):
        rh, rw = await _serialized(lambda: t._replace(c, SA, SAP, token=td), lambda: t._patch(c, {"role": "librarian"}, token=tc))
    assert rh.status_code == 200 and rw.status_code == 403 and "no longer in effect" in rw.json()["detail"], (rh.status_code, rw.status_code, rw.text)
    assert await t._state(c) == ("sap_admin", [("sap_admin", None)]) and (await t._state(d))[0] == "super_admin"


async def t_self_demotion_racing_with_another_administrator_removing_that_users_role():
    # Case A: self-demotion first, then the removal of the (still-held) Super Admin assignment succeeds
    a, b = await t._mk("rm_a", SA, None, (LIB, None)), await t._mk("rm_b", SA)
    ta, _ = await t._session_for(a)
    tb, _ = await t._session_for(b)
    with _restricted_universe(a, b):
        rh, rw = await _serialized(lambda: t._patch(a, {"role": "librarian"}, token=ta), lambda: _remove_role(a, SA, tb))
    assert rh.status_code == 200 and rw.status_code == 200, (rh.status_code, rh.text, rw.status_code, rw.text)
    assert await t._state(a) == ("librarian", [("librarian", None)]) and (await t._state(b))[0] == "super_admin"
    # Case B: the removal commits first; the self-demotion then finds its actor is no longer a Super Admin (403)
    c, d = await t._mk("rm_c", SA, None, (LIB, None)), await t._mk("rm_d", SA)
    tc, _ = await t._session_for(c)
    td, _ = await t._session_for(d)
    with _restricted_universe(c, d):
        rh, rw = await _serialized(lambda: _remove_role(c, SA, td), lambda: t._patch(c, {"role": "librarian"}, token=tc))
    assert rh.status_code == 200 and rw.status_code == 403 and "no longer in effect" in rw.json()["detail"], (rh.status_code, rw.status_code, rw.text)
    assert await t._state(c) == ("librarian", [("librarian", None)]) and (await t._state(d))[0] == "super_admin"


async def t_free_running_self_targeted_races_never_leave_zero_super_admins():
    for i in range(4):
        a, b = await t._mk(f"fs{i}a", SA), await t._mk(f"fs{i}b", SA)
        ta, _ = await t._session_for(a)
        tb, _ = await t._session_for(b)
        with _restricted_universe(a, b):
            rs = _all_responses(await asyncio.gather(t._patch(a, {"is_active": False}, token=ta), t._patch(b, {"is_active": False}, token=tb), return_exceptions=True))
        assert sorted(r.status_code for r in rs) == [200, 400], [(r.status_code, r.text[:100]) for r in rs]
        assert await _active_sa(a, b) == 1
    for i in range(4):
        a, b = await t._mk(f"fd{i}a", SA), await t._mk(f"fd{i}b", SA)
        ta, _ = await t._session_for(a)
        tb, _ = await t._session_for(b)
        with _restricted_universe(a, b):
            rs = _all_responses(await asyncio.gather(t._patch(a, {"role": "librarian"}, token=ta), t._patch(b, {"role": "librarian"}, token=tb), return_exceptions=True))
        assert sorted(r.status_code for r in rs) == [200, 200], [(r.status_code, r.text[:100]) for r in rs]
        assert await _active_sa(a, b) == 2, "a legacy-role change that keeps the assignment does not reduce the active Super Admins"


# ═══ 8. PATCH /students/{id} ═══════════════════════════════════════════════

async def t_students_route_participates_in_the_protocol_for_a_layered_super_admin():
    # a Super Admin account is reachable through /students ONLY if it also holds a STUDENT assignment (layered)
    actor = await t._mk("st_a", SA)
    target = await t._mk("st_t", SA, None, (STU, None))
    ta, _ = await t._session_for(actor)
    with _restricted_universe(actor, target):
        r = await t._call("PATCH", f"/students/{target}", ta, json={"is_active": False})
        assert r.status_code == 200, (r.status_code, r.text[:200])                       # another active Super Admin (the actor) remains
    assert (await _snap(target))[1] is False
    # now make `last` the only active synthetic Super Admin and try to deactivate it through /students (self-targeted)
    last = await t._mk("st_l", SA, None, (STU, None))
    tl, _ = await t._session_for(last)
    async with AsyncSessionLocal() as db:
        await db.execute(update(User).where(User.id == actor).values(is_active=False))
        await db.commit()
    with _restricted_universe(last, actor):
        before = await _snap(last)
        r = await t._call("PATCH", f"/students/{last}", tl, json={"is_active": False})
    assert r.status_code == 400 and "at least one active Super Admin must remain" in r.json()["detail"], (r.status_code, r.text)
    assert await _snap(last) == before and before[1] is True, "the refused deactivation changes nothing"


async def t_ordinary_student_deactivation_is_unchanged():
    actor = await t._mk("os_a", SA)
    ta, _ = await t._session_for(actor)
    stu = await t._mk("os_s", STU)
    assert (await t._call("PATCH", f"/students/{stu}", ta, json={"is_active": False})).status_code == 200
    assert (await _snap(stu))[1] is False
    assert (await t._call("PATCH", f"/students/{stu}", ta, json={"is_active": True})).status_code == 200
    assert (await _snap(stu))[1] is True
    assert (await t._call("PATCH", f"/students/{stu}", ta, json={"mobile": "9876500011"})).status_code == 200


TESTS = [
    ("stale authority: the actor's Super Admin assignment revoked while waiting -> 403, nothing changes", t_actor_assignment_revoked_while_waiting_is_rejected),
    ("stale authority: the actor deactivated while waiting -> 403, nothing changes", t_actor_deactivated_while_waiting_is_rejected),
    ("stale state: the target's roles changed while waiting are re-checked after the locks -> 409", t_target_roles_changed_while_waiting_are_rechecked_after_the_locks),
    ("stale authority is also rejected by update_user and remove_user_role", t_stale_authority_is_also_rejected_by_update_user_and_remove_user_role),
    ("mutual replacement (deterministic, 3x): one wins, the other gets a clean 403, one Super Admin remains", t_mutual_replacement_deterministic_one_wins_one_gets_a_clean_403),
    ("mutual replacement (free-running, 8x): never deadlocks, never 5xx", t_mutual_replacement_free_running_never_deadlocks),
    ("mutual deactivation through update_user serializes too (deterministic + free-running)", t_mutual_deactivation_via_update_user_serializes_too),
    ("mutual removal of Super Admin assignments through remove_user_role serializes too", t_mutual_removal_of_super_admin_assignments_serializes_too),
    ("concurrent add_user_role between Super Admins: no deadlock 500 (409/409/201/201)", t_concurrent_add_user_role_between_super_admins_has_no_deadlock_500),
    ("last-Super-Admin guard: refuses when no other remains, consulted only for Super Admin targets, changes nothing", t_last_super_admin_guard_rejects_when_the_count_reports_none_and_changes_nothing),
    ("last-Super-Admin guard: the real count excludes only the target (the acting Super Admin is counted)", t_the_real_guard_counts_the_locked_verified_actor_and_excludes_only_the_target),
    ("lock mode: FOR NO KEY UPDATE does not block foreign-key inserts; the FOR UPDATE control does", t_no_key_update_locks_do_not_block_foreign_key_inserts_but_for_update_would),
    ("existing update_user / remove_user_role behaviour unchanged", t_ordinary_update_user_and_remove_user_role_behaviour_is_unchanged),
    ("shared lock: every Super Admin-reducing path (5x5 pairings) serializes against every other, proven blocked on the one advisory key", t_every_super_admin_reducing_path_serializes_against_every_other_path),
    ("narrowed-universe count equals the real helper when unrestricted (test-seam sanity)", t_the_universe_narrowed_count_equals_the_real_helper_when_unrestricted),
    ("two Super Admins deactivating THEMSELVES: exactly one succeeds, the other is refused and unchanged", t_two_super_admins_deactivating_themselves_exactly_one_succeeds),
    ("two Super Admins demoting their legacy role: serialized by the shared lock, both keep authority (assignment retained)", t_two_super_admins_demoting_their_legacy_role_are_serialized_and_both_remain_super_admins),
    ("self-demotion racing with another administrator REPLACING that user (both orders)", t_self_demotion_racing_with_another_administrator_replacing_that_user),
    ("self-demotion racing with another administrator REMOVING that user's role (both orders)", t_self_demotion_racing_with_another_administrator_removing_that_users_role),
    ("free-running self-targeted races never leave zero Super Admins", t_free_running_self_targeted_races_never_leave_zero_super_admins),
    ("PATCH /students: a layered Super Admin account participates; the last one cannot be deactivated", t_students_route_participates_in_the_protocol_for_a_layered_super_admin),
    ("PATCH /students: ordinary student deactivation unchanged", t_ordinary_student_deactivation_is_unchanged),
]


async def main() -> int:
    print(f"Super Admin concurrency protocol — tag {t._TAG}")
    try:
        await t._setup()
        for name, fn in TESTS:
            await t._run(name, fn)
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(AuditLog).where(AuditLog.action == LOCKMODE_ACTION))
            await db.commit()
        await t._teardown()
        async with AsyncSessionLocal() as db:
            left = (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"{t._PFX}%")))).scalar_one()
            left_a = (await db.execute(select(func.count()).select_from(AuditLog).where(AuditLog.action.in_(["role_replaced", LOCKMODE_ACTION])))).scalar_one()
        print(f"cleanup: {left} leftover {t._PFX} users | leftover audit rows: {left_a}")
    print(f"\n{len(RESULTS.passed)} passed, {len(RESULTS.failed)} failed")
    for n, d in RESULTS.failed:
        print(f"  FAILED: {n} — {d}")
    return 1 if RESULTS.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
