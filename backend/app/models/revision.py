"""Post-approval revisions of a Synopsis, PPW or Advisory Committee (BUSINESS_LOGIC.md AS).

Lifecycle of one `RevisionRequest`:
  ma_pending -> hod_pending -> incharge_pending   (proceeding PDF approval: Major Advisor -> HOD -> Incharge)
     any of them may revert with a remark -> "reverted" (initiator re-uploads a proceeding and resubmits)
  -> editing      (proceeding approved: the student / Major Advisor / HOD makes the changes)
  -> resubmitted  (changes sent through the ORIGINAL approval chain of the Synopsis/PPW/Committee)
  -> approved     (that chain finished)
The starter's own step counts as done (an HOD-started committee revision skips the HOD step, an MA-started one the MA
step). One open revision per target at a time (partial unique index). `snapshot` keeps the previously approved
version (Super Admin only); for a Synopsis the old version is the approved row itself and the revision is a NEW
`Synopsis` row (`synopsis_type="revise"`, `parent_synopsis_id`) referenced by `new_target_id`.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

REVISION_MODULES = ("synopsis", "ppw", "advisory_committee")
REVISION_STATUSES = ("ma_pending", "hod_pending", "incharge_pending", "reverted", "editing", "resubmitted", "approved", "cancelled")
OPEN_REVISION_STATUSES = ("ma_pending", "hod_pending", "incharge_pending", "reverted", "editing", "resubmitted")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class RevisionRequest(Base):
    __tablename__ = "ams_revision_requests"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    module: Mapped[str] = mapped_column(String(30), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)          # the approved Synopsis / PPW / committee
    new_target_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))              # Synopsis only: the revised Synopsis row
    student_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="CASCADE"), nullable=False, index=True)
    revision_number: Mapped[int] = mapped_column(Integer, nullable=False)
    initiated_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="SET NULL"))
    initiator_role: Mapped[str] = mapped_column(String(20), nullable=False)                   # student / major_advisor / hod
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ma_pending")
    ma_approved_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="SET NULL"))
    ma_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    hod_approved_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="SET NULL"))
    hod_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    incharge_approved_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="SET NULL"))
    incharge_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reverted_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="SET NULL"))
    reverted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revert_remark: Mapped[str | None] = mapped_column(Text)
    snapshot: Mapped[dict | None] = mapped_column(JSON)        # previously approved version (PPW / committee), Super Admin only
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (
        Index("uq_revision_one_open", "module", "target_id", unique=True,
              postgresql_where=text("status IN ('ma_pending','hod_pending','incharge_pending','reverted','editing','resubmitted')")),
    )

    proceedings: Mapped[list["RevisionProceeding"]] = relationship(
        "RevisionProceeding", back_populates="revision", cascade="all, delete-orphan", order_by="RevisionProceeding.version_number")


class RevisionProceeding(Base):
    """Every uploaded proceeding PDF version (a re-upload after a revert is a new version; none is overwritten)."""
    __tablename__ = "ams_revision_proceedings"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_revision_requests.id", ondelete="CASCADE"), index=True)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_filename: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="SET NULL"))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (UniqueConstraint("revision_id", "version_number", name="uq_revision_proceeding_version"),)

    revision: Mapped["RevisionRequest"] = relationship("RevisionRequest", back_populates="proceedings")
