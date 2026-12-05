"""Fixed master OTP (BUSINESS_LOGIC.md AT.1, product owner's decision 2026-12-05): accepted for every OTP approval
(PPW, Progress Report, External Examiner, Admit Card) next to the real emailed OTP, without an OTP request, in every
environment. Set in `.env` as MASTER_OTP; an empty value switches it off. Never returned by the API or shown in the UI."""
import secrets

from app.core.config import settings


def is_master_otp(otp: str | None) -> bool:
    code = (settings.MASTER_OTP or "").strip()
    return bool(code and otp and secrets.compare_digest(otp.strip(), code))
