"""Faculty deletion requests (BUSINESS_LOGIC.md AO).

An HOD cannot remove a faculty member. They file a request with a mandatory reason; a Super Admin reviews
it with the dependency alerts and decides: deactivate, delete (hard, only when the account has no records),
or reject (remark required). `faculty_id` is SET NULL so the request survives a hard delete; the name/email
snapshots keep it readable afterwards."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

FACULTY_DELETION_STATUSES = ("pending", "approved", "rejected", "cancelled")
FACULTY_DELETION_DECISIONS = ("deactivated", "deleted")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class FacultyDeletionRequest(Base):
    __tablename__ = "ams_faculty_deletion_requests"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    faculty_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="SET NULL"), index=True)
    faculty_name_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    faculty_email_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    # The requesting HOD's ACTIVE department at request time (server-derived, never client-supplied).
    department_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_departments.id", ondelete="SET NULL"))
    requested_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="SET NULL"))
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    decision: Mapped[str | None] = mapped_column(String(20))           # deactivated / deleted (status=approved only)
    decision_remark: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="SET NULL"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (
        # At most one open request per faculty member, enforced by the database.
        Index("uq_faculty_deletion_one_pending", "faculty_id", unique=True, postgresql_where=text("status = 'pending'")),
    )

    faculty: Mapped["User | None"] = relationship("User", foreign_keys=[faculty_id])
    requester: Mapped["User | None"] = relationship("User", foreign_keys=[requested_by])
    decider: Mapped["User | None"] = relationship("User", foreign_keys=[decided_by])
    department: Mapped["Department | None"] = relationship("Department", foreign_keys=[department_id])


from app.models.user import Department, User  # noqa: E402,F401
