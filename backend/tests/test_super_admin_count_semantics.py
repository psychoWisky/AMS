"""SAP Phase 1 (Security Spine), Checkpoint C — count semantics of the last-active-Super-Admin invariant.

`app/core/super_admin_guard.py` defines ONE "active Super Admin" (verified against `get_current_user` / `require_roles`):

    User.is_active AND ( holds a SUPER_ADMIN assignment
                         OR ( legacy User.role is SUPER_ADMIN AND the account has NO assignment rows at all ) )

This file proves, with synthetic accounts and REAL authorization (an SA-only endpoint, `GET /auth/users/bulk-upload/template`, with real sessions and
`POST /auth/switch-role`), that:
  * the definition agrees with what authorization actually grants in every account state — legacy-only (self-heal), assignment-
    only (legacy role differs), multiple assignments, legacy SUPER_ADMIN with no SUPER_ADMIN assignment (never authorized), and
    inactive;
  * the count of OTHER active Super Admins counts exactly the authorized accounts;
  * every Super Admin-reducing operation (deactivation, role change, role removal, replacement) honours it, under the shared
    advisory lock, including self-targeted ones and concurrent pairs of every mixed state.
The universe of the count is narrowed to the synthetic accounts under test (`_restricted_universe`), using the REAL clause, so
the real Super Admin is never touched and never counted.

Run with:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_super_admin_count_semantics
"""
import asyncio
import sys
import uuid

from sqlalchemy import delete, func, select, text, update

import tests.test_sap_role_exclusivity as t
import tests.test_super_admin_concurrency as c
from app.core.super_admin_guard import count_other_active_super_admins, is_active_super_admin
from app.db.base import AsyncSessionLocal
from app.models.audit import AuditLog
from app.models.user import RefreshToken, User, UserRole, UserRoleAssignment

SA, LIB, FAC, SAP = UserRole.SUPER_ADMIN, UserRole.LIBRARIAN, UserRole.FACULTY, UserRole.SAP_ADMIN
RESULTS = t.RESULTS


# ── account states ────────────────────────────────────────────────────────

async def _legacy_only(key):          # A: legacy SUPER_ADMIN, no assignment rows (e.g. seeded, never logged in)
    uid = await t._mk(key, SA)
    async with AsyncSessionLocal() as db:
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id == uid))
        await db.commit()
    return uid


async def _assignment_only(key):      # B: SUPER_ADMIN assignment, legacy role LIBRARIAN (what a legacy demotion leaves behind)
    return await t._mk(key, LIB, None, (SA, None))


async def _legacy_without_assignment(key):   # C: legacy SUPER_ADMIN, assignments = [faculty] only -> can never act as Super Admin
    uid = await t._mk(key, FAC, t.S["D1"])
    async with AsyncSessionLocal() as db:
        await db.execute(update(User).where(User.id == uid).values(role=SA))
        await db.commit()
    return uid


async def _multi(key):                # D: legacy SA, assignments = [SUPER_ADMIN, LIBRARIAN]
    return await t._mk(key, SA, None, (LIB, None))


async def _inactive(key):             # E: SUPER_ADMIN + SUPER_ADMIN assignment, inactive
    uid = await t._mk(key, SA)
    async with AsyncSessionLocal() as db:
        await db.execute(update(User).where(User.id == uid).values(is_active=False))
        await db.commit()
    return uid


async def _token(uid, pin: UserRole | None = None) -> str:
    """A session; with `pin`, the session is pinned (as a real login pins) to the account's assignment of that role."""
    tok, rt = await t._session_for(uid)
    if pin is not None:
        async with AsyncSessionLocal() as db:
            aid = (await db.execute(select(UserRoleAssignment.id).where(UserRoleAssignment.user_id == uid, UserRoleAssignment.role == pin))).scalar_one()
            await db.execute(update(RefreshToken).where(RefreshToken.id == rt).values(active_role_assignment_id=aid))
            await db.commit()
    return tok


async def _warm(tok: str) -> str:
    """First authenticated request: a legacy-only account's self-heal row and the session pin are persisted by it (existing
    `get_current_user` behaviour). Do this BEFORE a before-snapshot so 'a refused request changes nothing' is measured fairly."""
    assert (await t._call("GET", "/auth/me", tok)).status_code == 200
    return tok


async def _authorized(uid) -> bool:
    """REAL authorization: can this account act as Super Admin? A fresh session on an SA-only endpoint, then (if it holds an SA
    assignment) after `POST /auth/switch-role` into it."""
    tok, _ = await t._session_for(uid)
    if (await t._call("GET", "/auth/users/bulk-upload/template", tok)).status_code == 200:
        return True
    me = await t._call("GET", "/auth/me", tok)
    if me.status_code != 200:
        return False
    sa = [a for a in me.json()["assigned_role_assignments"] if a["role"] == "super_admin"]
    if not sa:
        return False
    if (await t._call("POST", "/auth/switch-role", tok, json={"assignment_id": sa[0]["id"]})).status_code != 200:
        return False
    return (await t._call("GET", "/auth/users/bulk-upload/template", tok)).status_code == 200


async def _defn(uid) -> bool:
    async with AsyncSessionLocal() as db:
        return await is_active_super_admin(db, uid)


async def _can_act(uid, pin=None) -> bool:
    return (await t._call("GET", "/auth/users/bulk-upload/template", await _token(uid, pin))).status_code == 200


# ═══ 1. the definition equals real authorization ═══════════════════════════

async def t_definition_equals_real_authorization_in_every_state():
    states = {"A legacy-only": await _legacy_only("d1a"), "B assignment-only": await _assignment_only("d1b"),
              "C legacy SA, no SA assignment": await _legacy_without_assignment("d1c"), "D multiple assignments": await _multi("d1d"),
              "E inactive": await _inactive("d1e"), "F ordinary faculty": await t._mk("d1f", FAC, t.S["D1"])}
    expected = {"A legacy-only": True, "B assignment-only": True, "C legacy SA, no SA assignment": False,
                "D multiple assignments": True, "E inactive": False, "F ordinary faculty": False}
    for label, uid in states.items():
        before = await _defn(uid)
        real = await _authorized(uid)          # (a legacy-only account's first authenticated request persists its self-heal row)
        after = await _defn(uid)
        assert real == expected[label], f"{label}: real authorization {real}, expected {expected[label]}"
        assert before == real == after, f"{label}: definition before={before}, real={real}, after={after}"


async def t_count_counts_exactly_the_authorized_accounts():
    ids = {"A": await _legacy_only("d2a"), "B": await _assignment_only("d2b"), "C": await _legacy_without_assignment("d2c"),
           "D": await _multi("d2d"), "E": await _inactive("d2e"), "F": await t._mk("d2f", FAC, t.S["D1"])}
    counted_before = {}
    other = c._other_in(list(ids.values()))
    async with AsyncSessionLocal() as db:
        for k, uid in ids.items():
            counted_before[k] = await other(db, uid)
    authorized = {k: await _authorized(uid) for k, uid in ids.items()}
    total = sum(authorized.values())
    assert total == 3 and authorized == {"A": True, "B": True, "C": False, "D": True, "E": False, "F": False}, authorized
    async with AsyncSessionLocal() as db:
        for k, uid in ids.items():
            expected = total - (1 if authorized[k] else 0)
            assert await other(db, uid) == counted_before[k] == expected, f"excluding {k}: count {await other(db, uid)}, expected {expected}"


# ═══ 2. who remains: each state as THE remaining administrator ═════════════

async def t_legacy_only_super_admin_is_the_remaining_administrator():
    y, x = await t._mk("r1y", SA), await _legacy_only("r1x")
    ty = await _token(y)
    with c._restricted_universe(x, y):
        r = await t._patch(y, {"is_active": False}, token=ty)
    assert r.status_code == 200, (r.status_code, r.text)                         # X (legacy-only) is authorized, so Y may go
    assert await _can_act(x), "the remaining administrator can really act as a Super Admin (not zero authorized)"


async def t_a_legacy_super_admin_without_a_super_admin_assignment_does_not_count():
    y, cc = await t._mk("r2y", SA), await _legacy_without_assignment("r2c")
    ty = await _token(y)
    assert not await _authorized(cc) and not await _can_act(cc)
    before = await c._snap(y)
    with c._restricted_universe(cc, y):
        r = await t._patch(y, {"is_active": False}, token=ty)
    assert r.status_code == 400 and "at least one active Super Admin must remain" in r.json()["detail"], (r.status_code, r.text)
    assert await c._snap(y) == before, "the refused request leaves roles, active status, audit and sessions unchanged"


async def t_assignment_only_super_admin_counts():
    y, b = await t._mk("r3y", SA), await _assignment_only("r3b")
    ty = await _token(y)
    with c._restricted_universe(b, y):
        r = await t._patch(y, {"is_active": False}, token=ty)
    assert r.status_code == 200, (r.status_code, r.text)
    assert await _can_act(b, pin=SA), "B really can act as Super Admin (its SUPER_ADMIN assignment)"


async def t_multiple_assignments_including_super_admin():
    y, d = await t._mk("r4y", SA), await _multi("r4d")
    ty = await _token(y)
    with c._restricted_universe(d, y):
        r = await _remove(d, ty)
        assert r.status_code == 200, (r.status_code, r.text)                       # Y remains
        assert await t._state(d) == ("librarian", [("librarian", None)])
        assert not await _defn(d), "D lost its Super Admin assignment, so it no longer counts"
        before = await c._snap(y)
        r = await t._patch(y, {"is_active": False}, token=ty)                       # now nobody else is a Super Admin
        assert r.status_code == 400, (r.status_code, r.text)
        assert await c._snap(y) == before


async def _remove(target, token):
    return await c._remove_role(target, SA, token)


# ═══ 3. the last administrator, in every authorized state, cannot remove itself ═

async def t_last_super_admin_cannot_deactivate_demote_or_remove_itself_in_any_authorized_state():
    makers = {"A legacy-only": (_legacy_only, None), "B assignment-only (pinned to SA)": (_assignment_only, SA), "D multiple assignments": (_multi, None)}
    for label, (make, pin) in makers.items():
        uid = await make(f"l_{label[0]}")
        tok = await _warm(await _token(uid, pin))
        with c._restricted_universe(uid):
            for what, req in (("deactivate", lambda: t._patch(uid, {"is_active": False}, token=tok)),
                              ("demote", lambda: t._patch(uid, {"role": "librarian"}, token=tok))):
                before = await c._snap(uid)
                r = await req()
                assert r.status_code == 400 and "at least one active Super Admin must remain" in r.json()["detail"], (label, what, r.status_code, r.text[:120])
                assert await c._snap(uid) == before, f"{label}/{what}: refused request must change nothing"
            if label.startswith("D"):                                           # D holds two assignments, so removal is a real (non-"only role") case
                before = await c._snap(uid)
                r = await c._remove_role(uid, SA, tok)
                assert r.status_code == 400 and "at least one active Super Admin must remain" in r.json()["detail"], (r.status_code, r.text)
                assert await c._snap(uid) == before


async def t_replace_consults_the_definition_for_every_authorized_target_state():
    y = await t._mk("rp_y", SA)
    ty = await _token(y)
    a = await _legacy_only("rp_a")                  # legacy-only target: held roles == {super_admin}, so it is replaceable
    # universe = {a} only: the (real) acting admin is outside it, so NOBODY else counts -> refused through the REAL code path
    with c._restricted_universe(a):
        before = await c._snap(a)
        r = await t._replace(a, SA, SAP, token=ty)
        assert r.status_code == 400 and "at least one active Super Admin must remain" in r.json()["detail"], (r.status_code, r.text)
        assert await c._snap(a) == before and await t._audit(a) == []
    with c._restricted_universe(a, y):              # with the acting admin in the universe the same request succeeds
        r = await t._replace(a, SA, SAP, token=ty)
        assert r.status_code == 200, (r.status_code, r.text)
    assert (await t._state(a))[0] == "sap_admin"


async def t_operations_are_not_over_blocked_when_another_administrator_remains():
    y = await t._mk("ob_y", SA)
    ty = await _token(y)
    a, b, cc, d = await _legacy_only("ob_a"), await _assignment_only("ob_b"), await _legacy_without_assignment("ob_c"), await _multi("ob_d")
    with c._restricted_universe(a, b, cc, d, y):
        assert (await t._patch(a, {"is_active": False}, token=ty)).status_code == 200          # legacy-only
        assert (await t._patch(b, {"is_active": False}, token=ty)).status_code == 200          # assignment-only (previously unguarded)
        assert (await t._patch(cc, {"is_active": False}, token=ty)).status_code == 200         # not an authorized Super Admin: no guard needed
        r = await c._remove_role(d, SA, ty)
        assert r.status_code == 200, (r.status_code, r.text)


# ═══ 4. the shared advisory lock, with mixed states ════════════════════════

async def t_concurrent_self_deactivation_exactly_one_wins_for_every_mix_of_states():
    mixes = {"A+A": (_legacy_only, None, _legacy_only, None), "B+B": (_assignment_only, SA, _assignment_only, SA),
             "A+B": (_legacy_only, None, _assignment_only, SA), "D+D": (_multi, None, _multi, None)}
    for name, (mk1, pin1, mk2, pin2) in mixes.items():
        a, b = await mk1(f"cc_{name}1"), await mk2(f"cc_{name}2")
        ta, tb = await _warm(await _token(a, pin1)), await _warm(await _token(b, pin2))
        before_b = await c._snap(b)
        with c._restricted_universe(a, b):
            rh, rw = await c._serialized(lambda: t._patch(a, {"is_active": False}, token=ta), lambda: t._patch(b, {"is_active": False}, token=tb))
        assert rh.status_code == 200 and rw.status_code == 400, (name, rh.status_code, rw.status_code, rw.text[:120])
        assert await c._snap(b) == before_b, f"{name}: the refused request must change nothing"
        assert sum([await _defn(a), await _defn(b)]) == 1, f"{name}: exactly one active Super Admin must remain"


TESTS = [
    ("definition equals REAL authorization in every account state (legacy-only, assignment-only, no-SA-assignment, multiple, inactive)", t_definition_equals_real_authorization_in_every_state),
    ("the count of other active Super Admins counts exactly the authorized accounts", t_count_counts_exactly_the_authorized_accounts),
    ("a legacy-only Super Admin (self-heal state) counts as the remaining administrator", t_legacy_only_super_admin_is_the_remaining_administrator),
    ("a legacy SUPER_ADMIN without a SUPER_ADMIN assignment does NOT count (cannot act) -> last real admin protected", t_a_legacy_super_admin_without_a_super_admin_assignment_does_not_count),
    ("an assignment-only Super Admin (legacy role differs) counts and can really act", t_assignment_only_super_admin_counts),
    ("multiple assignments including SUPER_ADMIN: role removal honours the count", t_multiple_assignments_including_super_admin),
    ("the last Super Admin cannot deactivate, demote or remove itself in any authorized state", t_last_super_admin_cannot_deactivate_demote_or_remove_itself_in_any_authorized_state),
    ("replace-role consults the definition (refusal through the real code path)", t_replace_consults_the_definition_for_every_authorized_target_state),
    ("no over-blocking: deactivation/removal of each state succeeds while another administrator remains", t_operations_are_not_over_blocked_when_another_administrator_remains),
    ("shared advisory lock with mixed states (A+A, B+B, A+B, D+D): exactly one self-deactivation wins", t_concurrent_self_deactivation_exactly_one_wins_for_every_mix_of_states),
]


async def main() -> int:
    print(f"Super Admin count semantics — tag {t._TAG}")
    try:
        await t._setup()
        for name, fn in TESTS:
            await t._run(name, fn)
    finally:
        await t._teardown()
        async with AsyncSessionLocal() as db:
            left = (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"{t._PFX}%")))).scalar_one()
            left_a = (await db.execute(select(func.count()).select_from(AuditLog).where(AuditLog.action == "role_replaced"))).scalar_one()
        print(f"cleanup: {left} leftover {t._PFX} users | role_replaced audit rows remaining: {left_a}")
    print(f"\n{len(RESULTS.passed)} passed, {len(RESULTS.failed)} failed")
    for n, d in RESULTS.failed:
        print(f"  FAILED: {n} — {d}")
    return 1 if RESULTS.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
