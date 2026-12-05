"""Two-factor sign-in: after the password is verified the server emails a 6-digit OTP and returns a challenge id; the code plus that id completes the login.
The master OTP (app/core/master_otp.py) is accepted as the code. Used by the AMS login (/auth/login) and the SAP logins (/sap/auth/*)."""
import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from fastapi import HTTPException, Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.email import send_email
from app.core.master_otp import is_master_otp
from app.models.login_otp import LoginOtp
from app.models.user import User

OTP_MINUTES = 10
MAX_ATTEMPTS = 5
_BAD = "Incorrect or expired OTP. Please sign in again."
log = logging.getLogger(__name__)


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _hint(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:2]}***@{domain}"


async def start_challenge(db: AsyncSession, user: User, scope: str, portal: Optional[str] = None) -> dict:
    """Call after the password (and every other login rule) passed. Commits; emails the code; returns the challenge for the browser."""
    await db.execute(update(LoginOtp).where(LoginOtp.user_id == user.id, LoginOtp.used == False).values(used=True))  # noqa: E712  (a new sign-in voids older codes)
    code = f"{secrets.randbelow(1_000_000):06d}"
    row = LoginOtp(user_id=user.id, scope=scope, portal=portal, code_hash=_hash(code),
                   expires_at=datetime.now(timezone.utc) + timedelta(minutes=OTP_MINUTES))
    db.add(row)
    await db.commit()
    send_email(user.email, "AVFU — Sign-in OTP",
               f"Your one-time code to sign in is: {code}\n\nThis code is valid for {OTP_MINUTES} minutes. "
               "If you did not try to sign in, please change your password.")   # the code is never returned by the API
    return {"otp_required": True, "challenge_id": str(row.id), "email_hint": _hint(user.email), "expires_in_minutes": OTP_MINUTES}


async def consume_challenge(db: AsyncSession, challenge_id: str, otp: str, scope: str, request: Request) -> LoginOtp:
    """Checks the code for the challenge and marks it used; returns the row (caller loads the user and issues the session). Same 401 for every failure."""
    try:
        cid = UUID(challenge_id)
    except ValueError:
        raise HTTPException(401, _BAD)
    row = (await db.execute(select(LoginOtp).where(LoginOtp.id == cid, LoginOtp.scope == scope).with_for_update())).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if row is None or row.used or row.expires_at < now or row.attempts >= MAX_ATTEMPTS:
        raise HTTPException(401, _BAD)
    code = (otp or "").strip()
    if is_master_otp(code):
        log.warning("master OTP used to sign in: user=%s scope=%s ip=%s", row.user_id, scope, request.client.host if request.client else None)
    elif not secrets.compare_digest(_hash(code), row.code_hash):
        row.attempts += 1
        await db.commit()            # the failed attempt must survive the 401
        raise HTTPException(401, _BAD)
    row.used = True
    return row
