"""SAP_ADMIN role exclusivity — the single application-level implementation (SAP Phase 1, Checkpoint C).

The rule (identical to the database guard created by migration `0052_sap_security_spine`):
if a user holds `SAP_ADMIN` in EITHER the legacy `ams_users.role` OR any `ams_user_role_assignments`
row, then the legacy role is `SAP_ADMIN` and every assignment is `SAP_ADMIN`. It is enforced in both
directions — SAP_ADMIN cannot be granted to a user who holds another role, and no other role can be
granted to an SAP administrator.

The database triggers are the FINAL safeguard (they also catch direct SQL and concurrent grants that
slip past this check). This module exists so that every role-grant pathway rejects a conflicting grant
EARLY with a clear 409 instead of a generic integrity error at commit, and so the check lives in one
place. It is deliberately SAP-specific: it does not enforce, retrofit or refactor any other role's
rules (for example Super Admin's own exclusivity, which `add_user_role` still applies itself).

`lock_and_get_held_roles` takes `SELECT ... FOR NO KEY UPDATE` on the target user row, so concurrent
application-level grants to the SAME user serialize: the second waits for the first to commit and then
sees its committed rows (READ COMMITTED), exactly like the database guard's advisory lock does for
direct SQL.
"""
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User, UserRole, UserRoleAssignment

# The SAP-exclusive roles: a user holding one of them holds NO other role (legacy `User.role` or any assignment).
SAP_EXCLUSIVE_ROLES = frozenset({UserRole.SAP_ADMIN, UserRole.SAP_FINANCE})
_DISPLAY = {UserRole.SAP_ADMIN: "SAP Administrator", UserRole.SAP_FINANCE: "Finance & Accounts"}

# The messages the database guard raises (migrations 0052 / 0061); used to recognise them on an IntegrityError.
DB_EXCLUSIVITY_MARKER = "SAP_ADMIN is exclusive"
DB_EXCLUSIVITY_MARKERS = ("SAP_ADMIN is exclusive", "SAP_FINANCE is exclusive")

_EXCLUSIVE_HINT = (
    "SAP Administrator and Finance & Accounts are exclusive roles and cannot be combined with any other role. "
    "Use the replace-role operation to convert the account."
)


def _names(roles: set[UserRole]) -> str:
    return ", ".join(sorted(r.value for r in roles))


async def lock_and_get_held_roles(db: AsyncSession, user_id: UUID) -> set[UserRole]:
    """Lock the user row and return every role the user holds: the legacy `User.role` plus all assignment
    roles. Raises a 404 if the user does not exist."""
    # FOR NO KEY UPDATE (not FOR UPDATE): serializes concurrent grants to this user without blocking the FOR KEY SHARE
    # locks that foreign-key checks (`assigned_by`, audit actor) take on the same row — the source of a real deadlock.
    legacy = (await db.execute(select(User.role).where(User.id == user_id).with_for_update(key_share=True))).scalar_one_or_none()
    if legacy is None:
        raise HTTPException(status_code=404, detail="User not found.")
    assigned = (await db.execute(
        select(UserRoleAssignment.role).where(UserRoleAssignment.user_id == user_id)
    )).scalars().all()
    return {legacy, *assigned}


def check_compatible(held: set[UserRole], new_role: UserRole) -> None:
    """Pure rule check against an already-fetched role set. Raises a 409 for a conflicting grant."""
    if new_role in SAP_EXCLUSIVE_ROLES:
        others = held - {new_role}
        if others:
            raise HTTPException(
                status_code=409,
                detail=f"Cannot assign {_DISPLAY[new_role]}: this user already holds other roles ({_names(others)}). {_EXCLUSIVE_HINT}",
            )
    else:
        exclusive = held & SAP_EXCLUSIVE_ROLES
        if exclusive:
            name = _DISPLAY[sorted(exclusive, key=lambda r: r.value)[0]]
            raise HTTPException(
                status_code=409,
                detail=f"Cannot assign {new_role.value}: this user is a {name}. {_EXCLUSIVE_HINT}",
            )


async def assert_role_compatible(db: AsyncSession, user_id: UUID, new_role: UserRole) -> set[UserRole]:
    """Lock the target user and reject (409) a grant of `new_role` that would violate SAP_ADMIN exclusivity.
    Returns the roles the user held (for callers that need them). Call this BEFORE mutating anything."""
    held = await lock_and_get_held_roles(db, user_id)
    check_compatible(held, new_role)
    return held


def is_exclusivity_violation(exc: IntegrityError) -> bool:
    """True when an IntegrityError came from the database exclusivity guard (migrations 0052 / 0061)."""
    text = str(getattr(exc, "orig", exc))
    return any(m in text for m in DB_EXCLUSIVITY_MARKERS)
