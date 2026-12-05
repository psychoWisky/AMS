"""Second login step: one row per password-verified sign-in waiting for its emailed OTP (see app/core/login_otp.py)."""
import uuid
from datetime import datetime, timezone
from sqlalchemy import String, Boolean, Integer, DateTime, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.dialects.postgresql import UUID
from app.db.base import Base


class LoginOtp(Base):
    __tablename__ = "ams_login_otps"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)   # also the challenge id the browser holds
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="CASCADE"), index=True)
    scope: Mapped[str] = mapped_column(String(10))                      # "ams" or "sap" — a challenge only completes the login it started
    portal: Mapped[str | None] = mapped_column(String(20), nullable=True)   # SAP only: the portal asked for (None = the single SAP login)
    code_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    used: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
