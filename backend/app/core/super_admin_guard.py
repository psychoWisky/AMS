"""Locking protocol and the single "active Super Admin" definition for operations that can take Super Admin authority away
from a user (SAP Phase 1, Checkpoint C — concurrency and count-semantics correction).

THE DEFINITION (one, used by every Super Admin-reducing path)
-------------------------------------------------------------
An account is an ACTIVE SUPER ADMIN when it can actually act as one under `get_current_user` / `require_roles(SUPER_ADMIN)`:

    User.is_active
    AND ( it holds a SUPER_ADMIN row in `ams_user_role_assignments`
          OR ( its legacy `User.role` is SUPER_ADMIN AND it has NO assignment rows at all ) )

Why exactly this (verified against app/core/dependencies.py):
  * `get_current_user` only resolves users with `is_active`; an inactive account gets 401 whatever it holds.
  * The role a request acts as is the active ASSIGNMENT (session-pinned, else the default pick). An account with a
    SUPER_ADMIN assignment can always become the active Super Admin (default pick or `POST /auth/switch-role`), whatever
    its legacy `User.role` says — including when the legacy role was changed to something else (a legacy "demotion" that
    leaves the assignment in place).
  * The legacy `User.role` grants authority in exactly one situation: an account with NO assignment rows at all is
    self-healed from it (a SUPER_ADMIN assignment is created at its first authenticated request, e.g. a seeded account
    that has not logged in yet).
  * A legacy SUPER_ADMIN whose assignments are all other roles can NEVER act as Super Admin (there is no assignment to
    switch into), so it must not be counted: counting it would let the last real Super Admin be removed.
Which session happens to be pinned to which assignment does not change who IS a Super Admin, only which role a given
session is acting as right now, so it is deliberately not part of the definition.

Why this module exists. `replace_user_role` (and the other Super Admin-reducing endpoints) check state and then change it.
Two concurrent requests can each pass their check against the other's not-yet-committed state — e.g. two Super Admins
replacing each other, or each deactivating themselves. Locking only the TARGET row also deadlocked in that case (each
request's foreign-key inserts for the audit entry and `assigned_by` needed a lock on the ACTOR row, which the other
request held `FOR UPDATE` as ITS target).

THE PROTOCOL. EVERY application path that can reduce the number of active Super Admins takes the same transaction-level
advisory lock first, so those operations are serialized against ONE another — including self-targeted ones, where the
actor and the target are the same row and per-row locks alone cannot serialize two different administrators acting on
themselves. The paths: replace_user_role, update_user (a Super Admin deactivating a user or changing a user's legacy role),
remove_user_role (removing a Super Admin assignment) and PATCH /students/{id} (deactivating an account — reachable for a
Super Admin only if the account also holds a STUDENT assignment).

  0. `pg_advisory_xact_lock(SUPER_ADMIN_SET_LOCK_KEY)` — the one shared key, taken BEFORE any row lock, authority re-check
     or count. Released automatically at commit/rollback, so nothing can leak it. Because it is always taken first, it
     cannot take part in a lock-ordering cycle with the row locks below.
  1. Lock the ACTING Super Admin's row and the TARGET's row, one statement per row, in ascending user-id order, with
     `FOR NO KEY UPDATE`. A fixed order means two requests that need the same pair can never wait on each other in a
     cycle; `NO KEY UPDATE` (not `UPDATE`) does not conflict with the `FOR KEY SHARE` locks that foreign-key checks take
     (`assigned_by`, audit actor), which was the source of the original deadlock.
  2. After the locks are held, re-verify that the actor STILL is an active Super Admin (the definition above). The actor's
     authority was resolved before the handler ran; a concurrent request that committed first may have revoked it.
  3. Only then re-read the target's current state and roles, apply the preconditions and the last-Super-Admin check
     (the target is an active Super Admin AND no OTHER active Super Admin exists — the count EXCLUDES the target, so a
     self-targeted operation is refused when nobody else remains), and change state, write the audit entry and revoke
     sessions in the same transaction.

Self-targeted operations (actor == target) are covered: the shared advisory lock serializes two administrators acting on
themselves, and the second one then sees the first one's committed change when it counts.

Not covered, by design: a write made OUTSIDE the application (direct SQL, scripts/migrations) — nothing in the application can
serialize those; and the database exclusivity triggers (migration 0052) concern SAP_ADMIN only, not the number of Super Admins.
"""
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User, UserRole, UserRoleAssignment

# One fixed key for the whole application: every Super Admin-reducing path takes this same lock. (8 ASCII bytes, so it is a
# positive bigint and obviously not a hash of any user id; the database exclusivity triggers use different, hashed keys.)
SUPER_ADMIN_SET_LOCK_KEY = int.from_bytes(b"AMS_SALK", "big")


def active_super_admin_clause():
    """SQL boolean over `User`: the single definition of an ACTIVE SUPER ADMIN (see the module docstring)."""
    holds_assignment = exists().where(UserRoleAssignment.user_id == User.id, UserRoleAssignment.role == UserRole.SUPER_ADMIN)
    has_any_assignment = exists().where(UserRoleAssignment.user_id == User.id)
    return and_(User.is_active == True, or_(holds_assignment, and_(User.role == UserRole.SUPER_ADMIN, ~has_any_assignment)))  # noqa: E712


async def is_active_super_admin(db: AsyncSession, user_id: UUID) -> bool:
    return (await db.execute(select(func.count(User.id)).where(User.id == user_id, active_super_admin_clause()))).scalar_one() > 0


async def count_other_active_super_admins(db: AsyncSession, exclude_user_id: UUID) -> int:
    """Active Super Admins (per the definition) other than `exclude_user_id`. After `lock_actor_and_target` the acting Super
    Admin is always among them unless it is the target; evaluated under the locks, it cannot be invalidated by a concurrent
    Super Admin-reducing request."""
    return (await db.execute(
        select(func.count(User.id)).where(User.id != exclude_user_id, active_super_admin_clause())
    )).scalar_one()


async def acquire_super_admin_set_lock(db: AsyncSession) -> None:
    """Step 0: the shared, transaction-scoped serialization lock for every operation that can reduce the active Super Admins."""
    await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": SUPER_ADMIN_SET_LOCK_KEY})


async def lock_users_in_order(db: AsyncSession, *user_ids: UUID) -> None:
    """Lock each user row `FOR NO KEY UPDATE`, one statement per row, in ascending id order (duplicates collapsed).
    A missing row is skipped; callers decide what a missing target means."""
    for uid in sorted(set(user_ids)):
        await db.execute(select(User.id).where(User.id == uid).with_for_update(key_share=True))


async def require_actor_still_super_admin(db: AsyncSession, actor_id: UUID) -> None:
    """Step 2 of the protocol. Must be called AFTER the locks are held. 403 if the actor's authority has lapsed."""
    if not await is_active_super_admin(db, actor_id):
        raise HTTPException(
            status_code=403,
            detail="Your Super Admin authority is no longer in effect (it was changed while this request was waiting); the request was not processed.",
        )


async def lock_actor_and_target(db: AsyncSession, actor_id: UUID, target_id: UUID) -> None:
    """Steps 0-2: the shared advisory lock, then both rows in ascending id order, then re-verify the actor. Every
    Super Admin-reducing path calls exactly this before reading any state it will act on."""
    await acquire_super_admin_set_lock(db)
    await lock_users_in_order(db, actor_id, target_id)
    await require_actor_still_super_admin(db, actor_id)
