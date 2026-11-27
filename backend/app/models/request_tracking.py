"""Request & approval tracking (BUSINESS_LOGIC.md AR).

* `RequestEvent` — an append-only audit log of approval actions for the workflows whose own tables keep only their
  CURRENT state (Advisory Committee, Course Registration). Every other workflow already stores full per-step history
  in its own cycle/stage or per-level columns, which the tracker reads directly (`app/core/request_tracker.py`).
* `RequestView` — when a user first opened a request in the tracker; separates the "New" tab from "Pending".
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class RequestEvent(Base):
    __tablename__ = "ams_request_events"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    module: Mapped[str] = mapped_column(String(40), nullable=False)
    request_id: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(30), nullable=False)       # submitted / resubmitted / approved / reverted / accepted / declined …
    stage_label: Mapped[str | None] = mapped_column(String(120))          # the level that acted, e.g. "HOD"
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="SET NULL"))
    actor_role: Mapped[str | None] = mapped_column(String(60))
    remark: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)

    __table_args__ = (Index("ix_request_events_request", "module", "request_id"),)


class RequestView(Base):
    __tablename__ = "ams_request_views"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="CASCADE"), nullable=False)
    module: Mapped[str] = mapped_column(String(40), nullable=False)
    request_id: Mapped[str] = mapped_column(String(64), nullable=False)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)

    __table_args__ = (UniqueConstraint("user_id", "module", "request_id", name="uq_request_view"),)
