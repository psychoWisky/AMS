"""SAP Phase 1 (Security Spine) — SAP authentication: login (one login for all three portals; the portal-specific logins remain), refresh, logout, me, change-password.

Design (see docs/SAP_IMPLEMENTATION_PLAN.md §4):
  * SAP reuses the existing AMS accounts and password hashes — there is no separate credential store.
  * A SAP login creates a SAP-SCOPED session: a `RefreshToken` row with `scope = 'sap'` whose `active_role_assignment_id`
    PINS the portal role (SAP_ADMIN for the administrator portal, the account's STUDENT assignment for the student
    portal — even when the account also holds staff roles). The access token carries `sid` (the session row) and
    `scope = 'sap'`; the refresh token carries `scope = 'sap'` and a unique `jti`.
  * Nothing the token says about the role is trusted: `get_sap_user` (app.core.dependencies) re-validates the session
    row, the account and the pinned assignment against the database on EVERY request and fails closed.
  * A SAP login never creates an AMS session, and the ordinary AMS login/refresh refuse SAP administrators / SAP
    sessions (app.api.v1.endpoints.auth).
  * Every login failure is the same 401 (unknown e-mail, wrong password, inactive account, wrong portal) and a dummy
    bcrypt verification is performed when there is no stored hash, so neither the response nor its timing reveals which.
"""
import hashlib
import uuid as uuid_lib
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field, model_validator
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.login_otp import start_challenge, consume_challenge
from app.core.dependencies import (
    SAP_PORTAL_ADMIN, SAP_PORTAL_FINANCE, SAP_PORTAL_STUDENT, SAP_SCOPE, get_assigned_role_assignments, get_sap_user, sap_portal_of,
    validate_sap_pin,
)
from app.core.security import create_access_token, create_refresh_token, decode_token, hash_password, verify_password
from app.db.base import get_db
from app.models.user import RefreshToken, User, UserRole, UserRoleAssignment

router = APIRouter(prefix="/sap/auth", tags=["SAP Auth"])

_LOGIN_FAILED = "Incorrect email or password."
_PORTAL_ROLE = {SAP_PORTAL_ADMIN: UserRole.SAP_ADMIN, SAP_PORTAL_STUDENT: UserRole.STUDENT, SAP_PORTAL_FINANCE: UserRole.SAP_FINANCE}
_dummy_hash: Optional[str] = None


class SapLoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class SapRefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=4096)


class SapChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(max_length=256)
    confirm_password: str = Field(max_length=256)

    @model_validator(mode="after")
    def _check(self):
        if len(self.new_password) < 8:
            raise ValueError("New password must be at least 8 characters.")
        if self.new_password != self.confirm_password:
            raise ValueError("New password and confirm password do not match.")
        if self.new_password == self.current_password:
            raise ValueError("New password must be different from the current password.")
        return self


def _safe_verify(plain: str, hashed: Optional[str]) -> bool:
    """Always performs one bcrypt verification (against a dummy hash when the account has none / does not exist) and
    never raises — a malformed stored hash or an over-long password is simply a failed login."""
    global _dummy_hash
    try:
        if not hashed:
            if _dummy_hash is None:
                _dummy_hash = hash_password(uuid_lib.uuid4().hex)
            verify_password(plain, _dummy_hash)
            return False
        return verify_password(plain, hashed)
    except Exception:
        return False


def _sap_user_dict(user: User, portal: str) -> dict:
    """Only what the SAP portals need. Deliberately no AMS roles, assignments, departments or profile data."""
    d = {
        "id": str(user.id), "email": user.email, "full_name": user.full_name, "portal": portal,
        "must_change_password": bool(user.must_change_password),
    }
    if portal == SAP_PORTAL_STUDENT:
        d["student_roll"] = user.student_roll
    return d


def _session_expired(row: RefreshToken) -> bool:
    created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - created > timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)


def _issue_sap_session(user: User, pinned: UserRoleAssignment, request: Request, db: AsyncSession) -> dict:
    """Creates a SAP-scoped session pinned to `pinned` and returns the token response. Never commits."""
    portal = sap_portal_of(pinned.role)
    sid = uuid_lib.uuid4()
    access = create_access_token(str(user.id), {"sid": str(sid), "scope": SAP_SCOPE})
    refresh = create_refresh_token(str(user.id), {"scope": SAP_SCOPE, "jti": uuid_lib.uuid4().hex})
    db.add(RefreshToken(
        id=sid, user_id=user.id, token_hash=hashlib.sha256(refresh.encode()).hexdigest(),
        device_info=(request.headers.get("user-agent", "") or "")[:500], active_role_assignment_id=pinned.id, scope=SAP_SCOPE,
    ))
    return {"access_token": access, "refresh_token": refresh, "token_type": "bearer", "portal": portal, "user": _sap_user_dict(user, portal)}


async def _pin_for_login(portal: str, user: User, db: AsyncSession) -> Optional[UserRoleAssignment]:
    """The assignment a login to `portal` would pin, or None when the account is not eligible for that portal."""
    role = _PORTAL_ROLE[portal]
    assignments = await get_assigned_role_assignments(user.id, db)
    if not assignments and user.role == role:
        # A legacy account with no assignment rows (the AMS login self-heals these the same way).
        healed = UserRoleAssignment(user_id=user.id, role=role, department_id=None)
        db.add(healed)
        await db.flush()
        assignments = [healed]
    for a in assignments:
        if a.role == role and validate_sap_pin(user, assignments, a.id) is not None:
            return a
    return None


# The order in which the single SAP login looks for the account's portal. The exclusive SAP roles (administrator, Finance & Accounts) can never be held together
# with any other role, so at most one portal can match for them; an account that is only a student matches the student portal.
_LOGIN_PORTAL_ORDER = (SAP_PORTAL_ADMIN, SAP_PORTAL_FINANCE, SAP_PORTAL_STUDENT)


async def _sap_login(portal: Optional[str], payload: SapLoginRequest, request: Request, db: AsyncSession) -> dict:
    """`portal` given: the portal-specific login (that portal or nothing). `portal` None: the single SAP login - the portal is the first of administrator, Finance &
    Accounts, student that the account is eligible for. Either way a failure is the same 401 and the server alone decides; nothing the client sends picks a role."""
    user = (await db.execute(select(User).where(User.email == payload.email.lower()))).scalar_one_or_none()
    password_ok = _safe_verify(payload.password, user.hashed_password if user else None)
    if user is None or not password_ok or not user.is_active:
        raise HTTPException(status_code=401, detail=_LOGIN_FAILED)
    pinned = await _first_pin(portal, user, db)
    if pinned is None:
        await db.rollback()
        raise HTTPException(status_code=401, detail=_LOGIN_FAILED)
    if settings.LOGIN_OTP_REQUIRED:
        return await start_challenge(db, user, "sap", portal)
    resp = _issue_sap_session(user, pinned, request, db)
    await db.commit()
    return resp


async def _first_pin(portal: Optional[str], user: User, db: AsyncSession) -> Optional[UserRoleAssignment]:
    for candidate in ((portal,) if portal else _LOGIN_PORTAL_ORDER):
        pinned = await _pin_for_login(candidate, user, db)
        if pinned is not None:
            return pinned
    return None


class SapLoginOtpRequest(BaseModel):
    challenge_id: str = Field(min_length=1, max_length=64)
    otp: str = Field(min_length=1, max_length=32)


@router.post("/login/verify")
async def login_verify(payload: SapLoginOtpRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """Second SAP login step: the emailed OTP (or the master OTP) for the challenge a SAP login returned. Account and portal are re-checked."""
    row = await consume_challenge(db, payload.challenge_id, payload.otp, "sap", request)
    user = (await db.execute(select(User).where(User.id == row.user_id))).scalar_one_or_none()
    pinned = await _first_pin(row.portal, user, db) if user is not None and user.is_active else None
    if pinned is None:
        await db.rollback()
        raise HTTPException(status_code=401, detail=_LOGIN_FAILED)
    resp = _issue_sap_session(user, pinned, request, db)
    await db.commit()
    return resp


@router.post("/login")
async def login(payload: SapLoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """The single SAP login (SAP Administrator, Finance & Accounts and SAP Student): the portal is derived from the account's role and returned as `portal`.
    The three portal-specific endpoints below remain and behave as before."""
    return await _sap_login(None, payload, request, db)


@router.post("/admin/login")
async def admin_login(payload: SapLoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """SAP Administrator portal login: an active account holding the exclusive SAP_ADMIN role."""
    return await _sap_login(SAP_PORTAL_ADMIN, payload, request, db)


@router.post("/finance/login")
async def finance_login(payload: SapLoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """SAP Finance & Accounts portal login: the single active account holding the exclusive SAP_FINANCE role."""
    return await _sap_login(SAP_PORTAL_FINANCE, payload, request, db)


@router.post("/student/login")
async def student_login(payload: SapLoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """SAP Student portal login: an active account with a STUDENT assignment (staff roles, if any, are ignored and never
    exposed). The session is pinned to that STUDENT assignment."""
    return await _sap_login(SAP_PORTAL_STUDENT, payload, request, db)


@router.post("/refresh")
async def refresh(payload: SapRefreshRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """Rotates a SAP refresh token. Accepts ONLY SAP-scoped refresh tokens (claim AND stored row); re-validates the
    session, the active account and the pinned role against the database; the token is consumed atomically so two
    concurrent refreshes cannot both succeed. An invalid pin / inactive account revokes the presented session."""
    claims = decode_token(payload.refresh_token, "refresh")
    if not claims or claims.get("scope") != SAP_SCOPE or not claims.get("sub"):
        raise HTTPException(status_code=401, detail="Invalid refresh token.")
    token_hash = hashlib.sha256(payload.refresh_token.encode()).hexdigest()
    row = (await db.execute(
        select(RefreshToken).where(RefreshToken.token_hash == token_hash, RefreshToken.scope == SAP_SCOPE, RefreshToken.is_revoked == False)  # noqa: E712
    )).scalar_one_or_none()
    if row is None or str(row.user_id) != str(claims["sub"]) or _session_expired(row):
        raise HTTPException(status_code=401, detail="Invalid refresh token.")
    consumed = await db.execute(
        update(RefreshToken).where(RefreshToken.id == row.id, RefreshToken.is_revoked == False).values(is_revoked=True)  # noqa: E712
    )
    if consumed.rowcount != 1:       # lost a race with a concurrent refresh / logout / revocation
        await db.rollback()
        raise HTTPException(status_code=401, detail="Invalid refresh token.")
    user = (await db.execute(select(User).where(User.id == row.user_id, User.is_active == True))).scalar_one_or_none()  # noqa: E712
    pinned = None
    if user is not None:
        assignments = await get_assigned_role_assignments(user.id, db)
        pinned = validate_sap_pin(user, assignments, row.active_role_assignment_id)
    if user is None or pinned is None:
        await db.commit()            # keep the revocation: a session whose role / account is gone stays dead
        raise HTTPException(status_code=401, detail="Invalid refresh token.")
    resp = _issue_sap_session(user, pinned, request, db)
    await db.commit()
    return resp


@router.post("/logout")
async def logout(db: AsyncSession = Depends(get_db), user: User = Depends(get_sap_user)):
    """Revokes the CURRENT SAP session (identified by the access token's `sid`, validated by `get_sap_user`). Both the
    refresh token and the access token stop working immediately — the access token is re-checked against this row on
    every request."""
    await db.execute(update(RefreshToken).where(RefreshToken.id == user._active_session.id).values(is_revoked=True))
    await db.commit()
    return {"message": "Signed out."}


@router.get("/me")
async def me(user: User = Depends(get_sap_user)):
    return _sap_user_dict(user, user.sap_portal)


@router.post("/change-password")
async def change_password(body: SapChangePasswordRequest, db: AsyncSession = Depends(get_db), user: User = Depends(get_sap_user)):
    """Changes the account's password (shared with AMS — one credential). Works while `must_change_password` is set (it is
    the way out of that state). Requires the current password. Every OTHER session of the account (SAP and AMS) is
    revoked; the current session continues and `must_change_password` is cleared, so there is no bypass of the
    temporary-password step: all other SAP routes stay closed until this succeeds."""
    if not _safe_verify(body.current_password, user.hashed_password):
        raise HTTPException(status_code=400, detail="Current password is incorrect.")
    user.hashed_password = hash_password(body.new_password)
    user.must_change_password = False
    revoked = await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.id != user._active_session.id, RefreshToken.is_revoked == False)  # noqa: E712
        .values(is_revoked=True)
    )
    await db.commit()
    return {"message": "Password changed.", "other_sessions_revoked": revoked.rowcount or 0}
