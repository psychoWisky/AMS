"""Faculty membership requests: an HOD adds an existing AVFU faculty member from ANOTHER College/Outstation to their
own department, or removes such a member again — both decided by a Super Admin (BUSINESS_LOGIC.md AP).

Approving an `add` grants the person a FACULTY `UserRoleAssignment` in the HOD's department (they reach it with the
existing Switch Role feature); approving a `remove` deletes exactly that assignment. The person's own home
department/account is never touched."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

MEMBERSHIP_REQUEST_KINDS = ("add", "remove")
MEMBERSHIP_REQUEST_STATUSES = ("pending", "approved", "rejected", "cancelled")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class FacultyMembershipRequest(Base):
    __tablename__ = "ams_faculty_membership_requests"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    faculty_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="CASCADE"), index=True, nullable=False)
    # The requesting HOD's ACTIVE department (server-derived) — the department the faculty is added to / removed from.
    department_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_departments.id", ondelete="CASCADE"), nullable=False)
    requested_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="SET NULL"))
    remark: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    decision_remark: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="SET NULL"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (
        # At most one open request per (faculty, department), whatever its kind.
        Index("uq_faculty_membership_one_pending", "faculty_id", "department_id", unique=True, postgresql_where=text("status = 'pending'")),
    )

    faculty: Mapped["User"] = relationship("User", foreign_keys=[faculty_id])
    requester: Mapped["User | None"] = relationship("User", foreign_keys=[requested_by])
    decider: Mapped["User | None"] = relationship("User", foreign_keys=[decided_by])
    department: Mapped["Department"] = relationship("Department", foreign_keys=[department_id])


from app.models.user import Department, User  # noqa: E402,F401
