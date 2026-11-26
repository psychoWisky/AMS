"""SAP Phase 2 (Semester Admission and Payment) models.

Migration map (each table is created by exactly one revision):
  0053_sap_academic_foundations  programme_structures, programme_terms, batches, student_profiles, student_progression, batch_corrections
  0054_sap_windows_admissions    admission_windows, admission_eligibility, semester_admissions
  0055_sap_files_clearance       files, clearance_form_templates, clearance_cases, clearance_submissions, clearance_reviews
  0056_sap_fee_obligations       fee_components, fee_structures, fee_structure_lines, fee_obligations, fee_obligation_lines
  0057_sap_payments_core         payments, payment_events, payment_status_history, gateway_verifications,
                                 payment_evidence, payment_evidence_reviews, payment_confirmations
  0058_sap_integrity_triggers    triggers / cross-table guards only (no tables)
  0059_sap_phase2_hardening      environment marker
  0060_sap_phase3_reconciliation gateway_attempts, reconciliation_runs, reconciliation_findings, worker_heartbeat, admission_reopenings

Design rules (see the SAP design report):
  * SAP owns its academic position. Nothing here writes `User.admission_year`, `User.academic_year_id`, enrolments or `ams_semesters`.
  * Three separate aggregates: fee obligation (what is owed), payment (a transaction/claim), semester admission (the outcome).
  * History is append-only (enforced by 0058 triggers); status columns that are mutable are cached projections of that history.
  * Foreign keys are RESTRICT: SAP records are never cascaded away by an AMS delete.
  * Money is `Numeric(12, 2)` (`Decimal` in Python); only full payment is supported in the initial release.
"""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Date, DateTime, ForeignKey, Identity, Index, Integer, Numeric, String, Text,
    UniqueConstraint, func, text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

_ZERO_UUID = "'00000000-0000-0000-0000-000000000000'::uuid"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


def _fk(target: str, *, nullable: bool = False, index: bool = False):
    return mapped_column(UUID(as_uuid=True), ForeignKey(target, ondelete="RESTRICT"), nullable=nullable, index=index)


def _ts(*, nullable: bool = False):
    return mapped_column(DateTime(timezone=True), nullable=nullable, default=None if nullable else _now)


# ═══ 0053 — academic foundations ═══════════════════════════════════════════════════════════════════════════════════════

STRUCTURE_STATUSES = ("draft", "active", "retired")


class ProgrammeStructure(Base):
    """A VERSIONED semester structure of one programme (`Program`). `draft` -> `active` -> `retired`; only a draft's terms can change
    (0058 trigger). A change to an active structure is made by cloning it into a new draft version."""
    __tablename__ = "ams_sap_programme_structures"
    id: Mapped[uuid.UUID] = _pk()
    programme_id: Mapped[uuid.UUID] = _fk("ams_programs.id", index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft")
    created_by: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True)
    created_at: Mapped[datetime] = _ts()
    activated_at: Mapped[datetime | None] = _ts(nullable=True)

    terms: Mapped[list["ProgrammeTerm"]] = relationship("ProgrammeTerm", back_populates="structure", order_by="ProgrammeTerm.sequence_no")

    __table_args__ = (
        UniqueConstraint("programme_id", "name", "version", name="uq_sap_structure_version"),
        CheckConstraint("status IN ('draft','active','retired')", name="ck_sap_structure_status"),
        Index("uq_sap_structure_one_active", "programme_id", "name", unique=True, postgresql_where=text("status = 'active'")),
    )


class ProgrammeTerm(Base):
    """One term (semester) of a structure. `sequence_no` is the global order within the programme (1..n)."""
    __tablename__ = "ams_sap_programme_terms"
    id: Mapped[uuid.UUID] = _pk()
    structure_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_sap_programme_structures.id", ondelete="CASCADE"), nullable=False, index=True)
    sequence_no: Mapped[int] = mapped_column(Integer, nullable=False)
    year_no: Mapped[int] = mapped_column(Integer, nullable=False)
    term_in_year: Mapped[int] = mapped_column(Integer, nullable=False)
    label: Mapped[str] = mapped_column(String(100), nullable=False)
    duration_months: Mapped[int | None] = mapped_column(Integer)
    is_final: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    structure: Mapped["ProgrammeStructure"] = relationship("ProgrammeStructure", back_populates="terms")

    __table_args__ = (
        UniqueConstraint("structure_id", "sequence_no", name="uq_sap_term_sequence"),
        UniqueConstraint("structure_id", "year_no", "term_in_year", name="uq_sap_term_year_slot"),
        CheckConstraint("sequence_no >= 1 AND year_no >= 1 AND term_in_year >= 1", name="ck_sap_term_positive"),
        CheckConstraint("duration_months IS NULL OR duration_months > 0", name="ck_sap_term_duration"),
        Index("uq_sap_term_one_final", "structure_id", unique=True, postgresql_where=text("is_final")),
    )


class Batch(Base):
    """A PROGRAMME-SPECIFIC original admission batch (the student's admission cohort, kept for the whole programme)."""
    __tablename__ = "ams_sap_batches"
    id: Mapped[uuid.UUID] = _pk()
    programme_id: Mapped[uuid.UUID] = _fk("ams_programs.id", index=True)
    admission_calendar_id: Mapped[uuid.UUID] = _fk("ams_academic_calendars.id", index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    created_by: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True)
    created_at: Mapped[datetime] = _ts()

    __table_args__ = (
        UniqueConstraint("programme_id", "admission_calendar_id", name="uq_sap_batch_programme_calendar"),
        UniqueConstraint("programme_id", "name", name="uq_sap_batch_programme_name"),
        CheckConstraint("status IN ('active','closed')", name="ck_sap_batch_status"),
    )


class StudentProfile(Base):
    """A student's SAP identity: original batch + the structure version they follow. `batch_id`/`structure_id`/`programme_id` are
    immutable under ordinary operations (0058 trigger); only the two-person batch-correction service may change `batch_id`."""
    __tablename__ = "ams_sap_student_profiles"
    student_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"), primary_key=True)
    programme_id: Mapped[uuid.UUID] = _fk("ams_programs.id", index=True)
    batch_id: Mapped[uuid.UUID] = _fk("ams_sap_batches.id", index=True)
    structure_id: Mapped[uuid.UUID] = _fk("ams_sap_programme_structures.id", index=True)
    created_by: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True)
    created_at: Mapped[datetime] = _ts()


PROGRESSION_CAUSES = ("import", "admin_assign", "admission", "manual_promote", "manual_demote", "correction")


class StudentProgression(Base):
    """Append-only progression history. Exactly one `is_current` row per student (partial unique index); a row is only ever updated
    to close it (`effective_to`, `is_current=false`). Written ONLY by `app.core.sap.progression.change_progression`."""
    __tablename__ = "ams_sap_student_progression"
    id: Mapped[uuid.UUID] = _pk()
    student_id: Mapped[uuid.UUID] = _fk("ams_users.id", index=True)
    term_id: Mapped[uuid.UUID] = _fk("ams_sap_programme_terms.id")
    state: Mapped[str] = mapped_column(String(30), nullable=False, default="active")
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    effective_from: Mapped[datetime] = _ts()
    effective_to: Mapped[datetime | None] = _ts(nullable=True)
    cause: Mapped[str] = mapped_column(String(30), nullable=False)
    admission_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_sap_semester_admissions.id", ondelete="RESTRICT", use_alter=True, name="fk_sap_progression_admission"), nullable=True)
    changed_by: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _ts()

    __table_args__ = (
        CheckConstraint("state IN ('active','programme_completed')", name="ck_sap_progression_state"),
        CheckConstraint("cause IN ('import','admin_assign','admission','manual_promote','manual_demote','correction')", name="ck_sap_progression_cause"),
        CheckConstraint("is_current = (effective_to IS NULL)", name="ck_sap_progression_current"),
        Index("uq_sap_progression_one_current", "student_id", unique=True, postgresql_where=text("is_current")),
    )


class BatchCorrection(Base):
    """A two-person (maker-checker) correction of a student's original batch. The approver must differ from the requester."""
    __tablename__ = "ams_sap_batch_corrections"
    id: Mapped[uuid.UUID] = _pk()
    student_id: Mapped[uuid.UUID] = _fk("ams_users.id", index=True)
    from_batch_id: Mapped[uuid.UUID] = _fk("ams_sap_batches.id")
    to_batch_id: Mapped[uuid.UUID] = _fk("ams_sap_batches.id")
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    requested_by: Mapped[uuid.UUID] = _fk("ams_users.id")
    requested_at: Mapped[datetime] = _ts()
    decided_by: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True)
    decided_at: Mapped[datetime | None] = _ts(nullable=True)
    decision_remark: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("status IN ('pending','approved','rejected')", name="ck_sap_batch_correction_status"),
        CheckConstraint("from_batch_id <> to_batch_id", name="ck_sap_batch_correction_differs"),
        CheckConstraint("btrim(reason) <> ''", name="ck_sap_batch_correction_reason"),
        CheckConstraint("decided_by IS NULL OR decided_by <> requested_by", name="ck_sap_batch_correction_two_person"),
        Index("uq_sap_batch_correction_one_pending", "student_id", unique=True, postgresql_where=text("status = 'pending'")),
    )


# ═══ 0054 — windows and admissions ════════════════════════════════════════════════════════════════════════════════════

WINDOW_STATUSES = ("draft", "open", "closed")
ADMISSION_STATUSES = ("applied", "clearance_approved", "awaiting_confirmation", "completed", "rejected", "cancelled", "needs_review")
ADMISSION_TERMINAL = ("completed", "rejected", "cancelled")


class AdmissionWindow(Base):
    """An admission window explicitly OPENED and CLOSED by a SAP administrator. Closing prevents NEW applications only."""
    __tablename__ = "ams_sap_admission_windows"
    id: Mapped[uuid.UUID] = _pk()
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    college_id: Mapped[uuid.UUID] = _fk("ams_colleges.id", index=True)
    programme_id: Mapped[uuid.UUID] = _fk("ams_programs.id", index=True)
    calendar_id: Mapped[uuid.UUID] = _fk("ams_academic_calendars.id", index=True)
    batch_id: Mapped[uuid.UUID] = _fk("ams_sap_batches.id", index=True)
    target_term_id: Mapped[uuid.UUID] = _fk("ams_sap_programme_terms.id")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft")
    opened_by: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True)
    opened_at: Mapped[datetime | None] = _ts(nullable=True)
    closed_by: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True)
    closed_at: Mapped[datetime | None] = _ts(nullable=True)
    created_by: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True)
    created_at: Mapped[datetime] = _ts()

    __table_args__ = (
        UniqueConstraint("programme_id", "calendar_id", "batch_id", "target_term_id", name="uq_sap_window_scope"),
        CheckConstraint("status IN ('draft','open','closed')", name="ck_sap_window_status"),
    )


class AdmissionEligibility(Base):
    """The administrator's explicit eligibility decision for one student in one window."""
    __tablename__ = "ams_sap_admission_eligibility"
    id: Mapped[uuid.UUID] = _pk()
    window_id: Mapped[uuid.UUID] = _fk("ams_sap_admission_windows.id", index=True)
    student_id: Mapped[uuid.UUID] = _fk("ams_users.id", index=True)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[uuid.UUID] = _fk("ams_users.id")
    decided_at: Mapped[datetime] = _ts()

    __table_args__ = (
        UniqueConstraint("window_id", "student_id", name="uq_sap_eligibility_window_student"),
        CheckConstraint("state IN ('eligible','ineligible')", name="ck_sap_eligibility_state"),
    )


class SemesterAdmission(Base):
    """A student's semester admission. Created when an ELIGIBLE student applies; completed ONLY by an explicit SAP administrator
    confirmation, which advances progression in the same transaction. Payment and clearance are separate aggregates."""
    __tablename__ = "ams_sap_semester_admissions"
    id: Mapped[uuid.UUID] = _pk()
    student_id: Mapped[uuid.UUID] = _fk("ams_users.id", index=True)
    window_id: Mapped[uuid.UUID] = _fk("ams_sap_admission_windows.id", index=True)
    target_term_id: Mapped[uuid.UUID] = _fk("ams_sap_programme_terms.id")
    calendar_id: Mapped[uuid.UUID] = _fk("ams_academic_calendars.id")
    from_progression_id: Mapped[uuid.UUID] = _fk("ams_sap_student_progression.id")
    completed_progression_id: Mapped[uuid.UUID | None] = _fk("ams_sap_student_progression.id", nullable=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="applied")
    applied_at: Mapped[datetime] = _ts()
    payment_confirmed_at: Mapped[datetime | None] = _ts(nullable=True)
    confirmed_by: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True)
    confirmed_at: Mapped[datetime | None] = _ts(nullable=True)
    rejected_by: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True)
    rejected_at: Mapped[datetime | None] = _ts(nullable=True)
    decision_remark: Mapped[str | None] = mapped_column(Text)
    reopen_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))   # 0060: administrator reopenings
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now, onupdate=_now)

    __table_args__ = (
        UniqueConstraint("student_id", "window_id", name="uq_sap_admission_student_window"),
        CheckConstraint("status IN ('applied','clearance_approved','awaiting_confirmation','completed','rejected','cancelled','needs_review')", name="ck_sap_admission_status"),
        Index("uq_sap_admission_active_target", "student_id", "target_term_id", "calendar_id", unique=True, postgresql_where=text("status <> 'cancelled'")),
    )


# ═══ 0055 — files and clearance ═══════════════════════════════════════════════════════════════════════════════════════

FILE_KINDS = ("clearance_template", "clearance_submission", "payment_evidence")
CLEARANCE_STATUSES = ("not_submitted", "submitted", "resubmitted", "returned_for_correction", "approved")


class SapFile(Base):
    """Immutable metadata of one privately stored file (see `app.core.sap.documents`). `owner_student_id` is NULL only for templates."""
    __tablename__ = "ams_sap_files"
    id: Mapped[uuid.UUID] = _pk()
    owner_student_id: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_filename: Mapped[str] = mapped_column(String(100), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    uploaded_by: Mapped[uuid.UUID] = _fk("ams_users.id")
    uploaded_at: Mapped[datetime] = _ts()

    __table_args__ = (
        CheckConstraint("kind IN ('clearance_template','clearance_submission','payment_evidence')", name="ck_sap_file_kind"),
        CheckConstraint("(kind = 'clearance_template') = (owner_student_id IS NULL)", name="ck_sap_file_owner"),
    )


class ClearanceFormTemplate(Base):
    """AVFU's prescribed clearance form, kept as a VERSIONED FILE only — the form's fields/contents are not modelled."""
    __tablename__ = "ams_sap_clearance_form_templates"
    id: Mapped[uuid.UUID] = _pk()
    window_id: Mapped[uuid.UUID | None] = _fk("ams_sap_admission_windows.id", nullable=True, index=True)  # NULL = global default
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    file_id: Mapped[uuid.UUID] = _fk("ams_sap_files.id")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    note: Mapped[str | None] = mapped_column(Text)
    published_by: Mapped[uuid.UUID] = _fk("ams_users.id")
    published_at: Mapped[datetime] = _ts()

    __table_args__ = (
        Index("uq_sap_template_scope_version", text(f"COALESCE(window_id, {_ZERO_UUID})"), "version", unique=True),
        Index("uq_sap_template_one_active", text(f"COALESCE(window_id, {_ZERO_UUID})"), unique=True, postgresql_where=text("is_active")),
    )


class ClearanceCase(Base):
    """One clearance case per admission. `status` is a cached projection of the append-only submissions/reviews and is re-derived
    from them whenever clearance is relied upon (`clearance.is_approved`)."""
    __tablename__ = "ams_sap_clearance_cases"
    id: Mapped[uuid.UUID] = _pk()
    admission_id: Mapped[uuid.UUID] = _fk("ams_sap_semester_admissions.id")
    template_id: Mapped[uuid.UUID | None] = _fk("ams_sap_clearance_form_templates.id", nullable=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="not_submitted")
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now, onupdate=_now)

    __table_args__ = (
        UniqueConstraint("admission_id", name="uq_sap_clearance_case_admission"),
        CheckConstraint("status IN ('not_submitted','submitted','resubmitted','returned_for_correction','approved')", name="ck_sap_clearance_status"),
    )


class ClearanceSubmission(Base):
    """One IMMUTABLE uploaded version of the completed clearance form."""
    __tablename__ = "ams_sap_clearance_submissions"
    id: Mapped[uuid.UUID] = _pk()
    case_id: Mapped[uuid.UUID] = _fk("ams_sap_clearance_cases.id", index=True)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    file_id: Mapped[uuid.UUID] = _fk("ams_sap_files.id")
    student_note: Mapped[str | None] = mapped_column(Text)
    submitted_by: Mapped[uuid.UUID] = _fk("ams_users.id")
    submitted_at: Mapped[datetime] = _ts()

    __table_args__ = (
        UniqueConstraint("case_id", "version_no", name="uq_sap_clearance_version"),
        UniqueConstraint("file_id", name="uq_sap_clearance_file"),
    )


class ClearanceReview(Base):
    """APPEND-ONLY review decision. `reopened` re-opens an already approved submission (SAP Admin only, remark mandatory)."""
    __tablename__ = "ams_sap_clearance_reviews"
    id: Mapped[uuid.UUID] = _pk()
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), nullable=False, unique=True)
    submission_id: Mapped[uuid.UUID] = _fk("ams_sap_clearance_submissions.id", index=True)
    decision: Mapped[str] = mapped_column(String(20), nullable=False)
    remark: Mapped[str | None] = mapped_column(Text)
    reviewed_by: Mapped[uuid.UUID] = _fk("ams_users.id")
    reviewed_at: Mapped[datetime] = _ts()

    __table_args__ = (
        CheckConstraint("decision IN ('approved','returned','reopened')", name="ck_sap_clearance_review_decision"),
        CheckConstraint("decision = 'approved' OR (remark IS NOT NULL AND btrim(remark) <> '')", name="ck_sap_clearance_review_remark"),
        Index("uq_sap_clearance_one_initial_decision", "submission_id", unique=True, postgresql_where=text("decision IN ('approved','returned')")),
        Index("uq_sap_clearance_one_reopen", "submission_id", unique=True, postgresql_where=text("decision = 'reopened'")),
    )


# ═══ 0056 — fees and obligations ══════════════════════════════════════════════════════════════════════════════════════

class FeeComponent(Base):
    __tablename__ = "ams_sap_fee_components"
    id: Mapped[uuid.UUID] = _pk()
    code: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_by: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True)
    created_at: Mapped[datetime] = _ts()


class FeeStructure(Base):
    """A versioned fee structure for (programme, academic calendar, term[, batch]). Draft -> active -> retired; never edited once active."""
    __tablename__ = "ams_sap_fee_structures"
    id: Mapped[uuid.UUID] = _pk()
    programme_id: Mapped[uuid.UUID] = _fk("ams_programs.id", index=True)
    calendar_id: Mapped[uuid.UUID] = _fk("ams_academic_calendars.id", index=True)
    term_id: Mapped[uuid.UUID] = _fk("ams_sap_programme_terms.id", index=True)
    batch_id: Mapped[uuid.UUID | None] = _fk("ams_sap_batches.id", nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft")
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    effective_from: Mapped[date | None] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    created_by: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True)
    created_at: Mapped[datetime] = _ts()
    activated_at: Mapped[datetime | None] = _ts(nullable=True)

    lines: Mapped[list["FeeStructureLine"]] = relationship("FeeStructureLine", back_populates="structure", order_by="FeeStructureLine.sort_order")

    __table_args__ = (
        CheckConstraint("status IN ('draft','active','retired')", name="ck_sap_fee_structure_status"),
        CheckConstraint("currency = 'INR'", name="ck_sap_fee_structure_currency"),
        CheckConstraint("effective_to IS NULL OR effective_from IS NULL OR effective_to >= effective_from", name="ck_sap_fee_structure_dates"),
        Index("uq_sap_fee_structure_version", "programme_id", "calendar_id", "term_id", text(f"COALESCE(batch_id, {_ZERO_UUID})"), "version", unique=True),
        Index("uq_sap_fee_structure_one_active", "programme_id", "calendar_id", "term_id", text(f"COALESCE(batch_id, {_ZERO_UUID})"), unique=True, postgresql_where=text("status = 'active'")),
    )


class FeeStructureLine(Base):
    __tablename__ = "ams_sap_fee_structure_lines"
    id: Mapped[uuid.UUID] = _pk()
    structure_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_sap_fee_structures.id", ondelete="CASCADE"), nullable=False, index=True)
    component_id: Mapped[uuid.UUID] = _fk("ams_sap_fee_components.id")
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    structure: Mapped["FeeStructure"] = relationship("FeeStructure", back_populates="lines")
    component: Mapped["FeeComponent"] = relationship("FeeComponent")

    __table_args__ = (
        UniqueConstraint("structure_id", "component_id", name="uq_sap_fee_line_component"),
        CheckConstraint("amount >= 0", name="ck_sap_fee_line_amount"),
    )


class FeeObligation(Base):
    """What the student owes for ONE admission: a frozen snapshot (immutable amount/currency/lines). Full payment only — there are
    deliberately no partial-payment columns. `paid` is set ONLY by an administrator's payment confirmation."""
    __tablename__ = "ams_sap_fee_obligations"
    id: Mapped[uuid.UUID] = _pk()
    student_id: Mapped[uuid.UUID] = _fk("ams_users.id", index=True)
    admission_id: Mapped[uuid.UUID] = _fk("ams_sap_semester_admissions.id", index=True)
    structure_id: Mapped[uuid.UUID] = _fk("ams_sap_fee_structures.id")
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="issued")
    paid_at: Mapped[datetime | None] = _ts(nullable=True)
    created_at: Mapped[datetime] = _ts()

    lines: Mapped[list["FeeObligationLine"]] = relationship("FeeObligationLine", back_populates="obligation", order_by="FeeObligationLine.sort_order")

    __table_args__ = (
        CheckConstraint("status IN ('issued','paid','cancelled')", name="ck_sap_obligation_status"),
        CheckConstraint("currency = 'INR'", name="ck_sap_obligation_currency"),
        CheckConstraint("total_amount > 0", name="ck_sap_obligation_total"),
        Index("uq_sap_obligation_one_per_admission", "admission_id", unique=True, postgresql_where=text("status <> 'cancelled'")),
    )


class FeeObligationLine(Base):
    """Immutable snapshot line (component code/name/amount copied at issue time; no live reference to the structure's line)."""
    __tablename__ = "ams_sap_fee_obligation_lines"
    id: Mapped[uuid.UUID] = _pk()
    obligation_id: Mapped[uuid.UUID] = _fk("ams_sap_fee_obligations.id", index=True)
    component_code: Mapped[str] = mapped_column(String(40), nullable=False)
    component_name: Mapped[str] = mapped_column(String(200), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    obligation: Mapped["FeeObligation"] = relationship("FeeObligation", back_populates="lines")

    __table_args__ = (CheckConstraint("amount >= 0", name="ck_sap_obligation_line_amount"),)


# ═══ 0057 — payments ══════════════════════════════════════════════════════════════════════════════════════════════════

PAYMENT_METHODS = ("online", "offline")
PAYMENT_STATUSES = (
    "created", "initiated", "pending", "gateway_verified", "awaiting_evidence", "awaiting_offline_review",
    "confirmed", "rejected", "failed", "cancelled", "expired", "needs_review",
)
# One payment may be open per obligation (full payment only): these statuses count as "open".
OPEN_PAYMENT_STATUSES = ("created", "initiated", "pending", "gateway_verified", "awaiting_evidence", "awaiting_offline_review")


class Payment(Base):
    """The FINANCIAL record of one payment (online transaction or offline claim). Evidence status (offline) is kept in the evidence
    tables and never overloads this status: a returned receipt is NOT a failed transaction."""
    __tablename__ = "ams_sap_payments"
    id: Mapped[uuid.UUID] = _pk()
    obligation_id: Mapped[uuid.UUID] = _fk("ams_sap_fee_obligations.id", index=True)
    student_id: Mapped[uuid.UUID] = _fk("ams_users.id", index=True)
    method: Mapped[str] = mapped_column(String(10), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    gateway_code: Mapped[str | None] = mapped_column(String(30))
    is_simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    merchant_order_ref: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    gateway_txn_ref: Mapped[str | None] = mapped_column(String(100))
    idempotency_key: Mapped[str] = mapped_column(String(100), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    initiated_at: Mapped[datetime | None] = _ts(nullable=True)
    expires_at: Mapped[datetime | None] = _ts(nullable=True)
    verified_at: Mapped[datetime | None] = _ts(nullable=True)
    last_verify_attempt_at: Mapped[datetime | None] = _ts(nullable=True)
    review_reason: Mapped[str | None] = mapped_column(String(40))          # 0060: why the payment is (or was last) in `needs_review`
    confirmed_at: Mapped[datetime | None] = _ts(nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now, onupdate=_now)

    __table_args__ = (
        UniqueConstraint("obligation_id", "idempotency_key", name="uq_sap_payment_idempotency"),
        CheckConstraint("method IN ('online','offline')", name="ck_sap_payment_method"),
        CheckConstraint(
            "status IN ('created','initiated','pending','gateway_verified','awaiting_evidence','awaiting_offline_review',"
            "'confirmed','rejected','failed','cancelled','expired','needs_review')", name="ck_sap_payment_status"),
        CheckConstraint("amount > 0 AND currency = 'INR'", name="ck_sap_payment_amount"),
        CheckConstraint("(method = 'online') = (gateway_code IS NOT NULL)", name="ck_sap_payment_gateway_by_method"),
        CheckConstraint("is_simulated = COALESCE(gateway_code = 'simulator', false)", name="ck_sap_payment_simulated_flag"),
        Index("uq_sap_payment_gateway_txn", "gateway_code", "gateway_txn_ref", unique=True, postgresql_where=text("gateway_txn_ref IS NOT NULL")),
        Index(
            "uq_sap_payment_one_open", "obligation_id", unique=True,
            postgresql_where=text("status IN ('created','initiated','pending','gateway_verified','awaiting_evidence','awaiting_offline_review')")),
        Index("ix_sap_payment_status_created", "status", "created_at"),
    )


class PaymentEvent(Base):
    """APPEND-ONLY record of every gateway/return/reconcile message received (valid or not). `dedupe_key` makes replays harmless."""
    __tablename__ = "ams_sap_payment_events"
    id: Mapped[uuid.UUID] = _pk()
    payment_id: Mapped[uuid.UUID | None] = _fk("ams_sap_payments.id", nullable=True, index=True)
    gateway_code: Mapped[str] = mapped_column(String(30), nullable=False)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    event_kind: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_order_ref: Mapped[str | None] = mapped_column(String(64))
    sanitized_payload: Mapped[dict | None] = mapped_column(JSONB)
    raw_body_sha256: Mapped[str | None] = mapped_column(String(64))
    signature_state: Mapped[str] = mapped_column(String(20), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    outcome: Mapped[str | None] = mapped_column(String(30))
    received_at: Mapped[datetime] = _ts()
    processed_at: Mapped[datetime | None] = _ts(nullable=True)

    __table_args__ = (
        CheckConstraint("source IN ('callback','return','status_query','reconcile','admin','simulator')", name="ck_sap_event_source"),
        CheckConstraint("signature_state IN ('valid','invalid','not_applicable')", name="ck_sap_event_signature"),
    )


class PaymentStatusHistory(Base):
    __tablename__ = "ams_sap_payment_status_history"
    id: Mapped[uuid.UUID] = _pk()
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), nullable=False, unique=True)
    payment_id: Mapped[uuid.UUID] = _fk("ams_sap_payments.id", index=True)
    from_status: Mapped[str | None] = mapped_column(String(30))
    to_status: Mapped[str] = mapped_column(String(30), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True)
    reason: Mapped[str | None] = mapped_column(Text)
    event_id: Mapped[uuid.UUID | None] = _fk("ams_sap_payment_events.id", nullable=True)
    at: Mapped[datetime] = _ts()

    __table_args__ = (CheckConstraint("actor_type IN ('student','admin','system','gateway','reconciler')", name="ck_sap_history_actor"),)


class GatewayVerification(Base):
    """APPEND-ONLY authoritative server-side verification of an ONLINE payment (signature result + status-query result)."""
    __tablename__ = "ams_sap_gateway_verifications"
    id: Mapped[uuid.UUID] = _pk()
    payment_id: Mapped[uuid.UUID] = _fk("ams_sap_payments.id", index=True)
    event_id: Mapped[uuid.UUID | None] = _fk("ams_sap_payment_events.id", nullable=True)
    signature_valid: Mapped[bool | None] = mapped_column(Boolean)
    status_query_status: Mapped[str] = mapped_column(String(30), nullable=False)
    status_query_at: Mapped[datetime] = _ts()
    gateway_txn_ref: Mapped[str | None] = mapped_column(String(100))
    gateway_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    gateway_currency: Mapped[str | None] = mapped_column(String(3))
    raw_response_sha256: Mapped[str | None] = mapped_column(String(64))
    sanitized_response: Mapped[dict | None] = mapped_column(JSONB)
    outcome: Mapped[str] = mapped_column(String(30), nullable=False)
    verified_at: Mapped[datetime] = _ts()

    __table_args__ = (CheckConstraint("outcome IN ('accepted','mismatch','not_success','unknown')", name="ck_sap_verification_outcome"),)


class PaymentEvidence(Base):
    """One IMMUTABLE version of offline payment proof. Its status is derived from `PaymentEvidenceReview` (none = pending review)."""
    __tablename__ = "ams_sap_payment_evidence"
    id: Mapped[uuid.UUID] = _pk()
    payment_id: Mapped[uuid.UUID] = _fk("ams_sap_payments.id", index=True)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    file_id: Mapped[uuid.UUID] = _fk("ams_sap_files.id")
    declared_reference: Mapped[str | None] = mapped_column(String(100))
    student_note: Mapped[str | None] = mapped_column(Text)
    submitted_by: Mapped[uuid.UUID] = _fk("ams_users.id")
    submitted_at: Mapped[datetime] = _ts()

    __table_args__ = (
        UniqueConstraint("payment_id", "version_no", name="uq_sap_evidence_version"),
        UniqueConstraint("file_id", name="uq_sap_evidence_file"),
    )


class PaymentEvidenceReview(Base):
    """APPEND-ONLY, exactly one decision per evidence version: `accepted` (verified against records AND confirmed, one action),
    `returned` (correction requested, remark mandatory) or `rejected` (final refusal, remark mandatory)."""
    __tablename__ = "ams_sap_payment_evidence_reviews"
    id: Mapped[uuid.UUID] = _pk()
    evidence_id: Mapped[uuid.UUID] = _fk("ams_sap_payment_evidence.id")
    decision: Mapped[str] = mapped_column(String(20), nullable=False)
    remark: Mapped[str | None] = mapped_column(Text)
    verified_against_records: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reviewed_by: Mapped[uuid.UUID] = _fk("ams_users.id")
    reviewed_at: Mapped[datetime] = _ts()

    __table_args__ = (
        UniqueConstraint("evidence_id", name="uq_sap_evidence_one_decision"),
        CheckConstraint("decision IN ('accepted','returned','rejected')", name="ck_sap_evidence_decision"),
        CheckConstraint("decision = 'accepted' OR (remark IS NOT NULL AND btrim(remark) <> '')", name="ck_sap_evidence_remark"),
        CheckConstraint("decision <> 'accepted' OR verified_against_records", name="ck_sap_evidence_attested"),
    )


class PaymentConfirmation(Base):
    """The SAP administrator's explicit confirmation of a payment — the ONLY thing that satisfies the admission's payment requirement."""
    __tablename__ = "ams_sap_payment_confirmations"
    id: Mapped[uuid.UUID] = _pk()
    payment_id: Mapped[uuid.UUID] = _fk("ams_sap_payments.id")
    obligation_id: Mapped[uuid.UUID] = _fk("ams_sap_fee_obligations.id")
    confirmed_by: Mapped[uuid.UUID] = _fk("ams_users.id")
    confirmed_at: Mapped[datetime] = _ts()
    basis: Mapped[str] = mapped_column(String(30), nullable=False)
    verification_id: Mapped[uuid.UUID | None] = _fk("ams_sap_gateway_verifications.id", nullable=True)
    evidence_id: Mapped[uuid.UUID | None] = _fk("ams_sap_payment_evidence.id", nullable=True)
    remark: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("payment_id", name="uq_sap_confirmation_payment"),
        Index("uq_sap_confirmation_one_per_obligation", "obligation_id", unique=True),      # 0060: one confirmation per fee obligation
        CheckConstraint("basis IN ('gateway_verification','offline_records_review')", name="ck_sap_confirmation_basis"),
        CheckConstraint(
            "(basis = 'gateway_verification' AND verification_id IS NOT NULL AND evidence_id IS NULL) OR "
            "(basis = 'offline_records_review' AND evidence_id IS NOT NULL AND verification_id IS NULL)", name="ck_sap_confirmation_basis_ref"),
    )


# ═══ 0059 — database-resident environment marker ═══════════════════════════════════════════════════════════════════════

class SapEnvironment(Base):
    """Single-row marker of the environment THIS DATABASE belongs to (see `app.core.sap.environment`). The integrity triggers accept
    simulated payments only when it says development/test. Written by migration 0059; changed only by an explicit operator transaction."""
    __tablename__ = "ams_sap_environment"
    singleton: Mapped[bool] = mapped_column(Boolean, primary_key=True, default=True, server_default=text("true"))
    value: Mapped[str] = mapped_column(String(20), nullable=False)
    set_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("singleton", name="ck_sap_environment_singleton"),
        CheckConstraint("value IN ('development','test','testing','staging','pilot','production')", name="ck_sap_environment_value"),
    )


# ═══ 0060 — Phase 3: gateway attempts, reconciliation, worker heartbeat, admission reopening ═══════════════════════════

# Structured reason a payment sits in `needs_review` (NULL for rows that entered review before 0060). The two `*_paid` reasons mean the
# obligation was ALREADY PAID when this payment succeeded: such a payment is never credited and has no automatic way out (AVFU's refund
# policy is pending) - an administrator can only add review notes to it.
REVIEW_REASONS = (
    "late_success_after_expiry", "late_success_after_close", "amount_mismatch", "currency_mismatch", "transaction_reference_mismatch",
    "transaction_reference_conflict", "gateway_contradiction", "duplicate_payment", "obligation_already_paid", "other",
)
DUPLICATE_REVIEW_REASONS = ("duplicate_payment", "obligation_already_paid")
ATTEMPT_OUTCOMES = ("ok", "unknown_status", "timeout", "connection", "service_error", "rejected", "malformed_response", "not_configured", "error")
FINDING_KINDS = (
    "gateway_unresolved", "verification_error", "unprocessed_callback", "late_success", "amount_or_reference_mismatch", "duplicate_payment",
    "manual_review", "verified_unconfirmed", "confirmed_not_admitted",
)


class GatewayAttempt(Base):
    """APPEND-ONLY log of every call SAP made to a gateway (status query / checkout): outcome and timing only. No payload, no secret, no
    exception message - so an outage (`timeout`, `connection`, `service_error`) can be told apart from a genuine failed payment."""
    __tablename__ = "ams_sap_gateway_attempts"
    id: Mapped[uuid.UUID] = _pk()
    payment_id: Mapped[uuid.UUID | None] = _fk("ams_sap_payments.id", nullable=True, index=True)
    gateway_code: Mapped[str] = mapped_column(String(30), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    outcome: Mapped[str] = mapped_column(String(30), nullable=False)
    error_class: Mapped[str | None] = mapped_column(String(60))
    status_seen: Mapped[str | None] = mapped_column(String(40))
    tries: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="system")
    attempted_at: Mapped[datetime] = _ts()

    __table_args__ = (
        CheckConstraint("kind IN ('status_query','checkout')", name="ck_sap_attempt_kind"),
        CheckConstraint("outcome IN ('ok','unknown_status','timeout','connection','service_error','rejected','malformed_response','not_configured','error')", name="ck_sap_attempt_outcome"),
        Index("ix_sap_attempt_payment_at", "payment_id", "attempted_at"),
    )


class ReconciliationRun(Base):
    """One pass of the payment reconciliation (worker or administrator). At most one may be `running` (partial unique index)."""
    __tablename__ = "ams_sap_reconciliation_runs"
    id: Mapped[uuid.UUID] = _pk()
    started_at: Mapped[datetime] = _ts()
    finished_at: Mapped[datetime | None] = _ts(nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="running")
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="worker")
    lookback_days: Mapped[int] = mapped_column(Integer, nullable=False)
    gateway_health: Mapped[str | None] = mapped_column(String(20))
    counts: Mapped[dict | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(String(200))

    __table_args__ = (
        CheckConstraint("status IN ('running','completed','failed','abandoned')", name="ck_sap_recon_status"),
        CheckConstraint("gateway_health IS NULL OR gateway_health IN ('ok','degraded','unavailable','not_checked')", name="ck_sap_recon_health"),
        Index("uq_sap_recon_one_running", text("(true)"), unique=True, postgresql_where=text("status = 'running'")),
    )


class ReconciliationFinding(Base):
    """A structured, de-duplicated reconciliation finding. At most one OPEN finding per (payment, kind): repeated runs refresh
    `last_seen_at` instead of adding rows, and a finding resolves itself when the condition is gone. A finding never changes a payment."""
    __tablename__ = "ams_sap_reconciliation_findings"
    id: Mapped[uuid.UUID] = _pk()
    payment_id: Mapped[uuid.UUID] = _fk("ams_sap_payments.id", index=True)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    first_seen_at: Mapped[datetime] = _ts()
    last_seen_at: Mapped[datetime] = _ts()
    resolved_at: Mapped[datetime | None] = _ts(nullable=True)
    detail: Mapped[dict | None] = mapped_column(JSONB)

    __table_args__ = (
        CheckConstraint("kind IN ('gateway_unresolved','verification_error','unprocessed_callback','late_success','amount_or_reference_mismatch',"
                        "'duplicate_payment','manual_review','verified_unconfirmed','confirmed_not_admitted')", name="ck_sap_finding_kind"),
        Index("uq_sap_finding_open", "payment_id", "kind", unique=True, postgresql_where=text("resolved_at IS NULL")),
    )


class WorkerHeartbeat(Base):
    """Last-run information of a background worker (one row per worker name)."""
    __tablename__ = "ams_sap_worker_heartbeat"
    worker: Mapped[str] = mapped_column(String(40), primary_key=True)
    started_at: Mapped[datetime | None] = _ts(nullable=True)
    last_run_at: Mapped[datetime | None] = _ts(nullable=True)
    last_success_at: Mapped[datetime | None] = _ts(nullable=True)
    last_error_at: Mapped[datetime | None] = _ts(nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(200))
    run_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_counts: Mapped[dict | None] = mapped_column(JSONB)
    poll_interval_seconds: Mapped[int | None] = mapped_column(Integer)
    environment: Mapped[str | None] = mapped_column(String(20))


class AdmissionReopening(Base):
    """IMMUTABLE record of a SAP Administrator reopening a rejected admission: who, when, why, and a snapshot of the rejection that was
    reopened (the original rejection event also stays in the audit log). `seq` is 1, 2, ... per admission and is the proof the
    admission guard trigger requires for a `rejected` -> non-terminal status change."""
    __tablename__ = "ams_sap_admission_reopenings"
    id: Mapped[uuid.UUID] = _pk()
    admission_id: Mapped[uuid.UUID] = _fk("ams_sap_semester_admissions.id", index=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    reopened_by: Mapped[uuid.UUID] = _fk("ams_users.id")
    reopened_at: Mapped[datetime] = _ts()
    remark: Mapped[str] = mapped_column(Text, nullable=False)
    previous_status: Mapped[str] = mapped_column(String(30), nullable=False)
    new_status: Mapped[str] = mapped_column(String(30), nullable=False)
    rejected_by: Mapped[uuid.UUID | None] = _fk("ams_users.id", nullable=True)
    rejected_at: Mapped[datetime | None] = _ts(nullable=True)
    rejection_remark: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("admission_id", "seq", name="uq_sap_reopening_seq"),
        CheckConstraint("btrim(remark) <> ''", name="ck_sap_reopening_remark"),
        CheckConstraint("previous_status = 'rejected' AND new_status IN ('applied','clearance_approved','awaiting_confirmation')", name="ck_sap_reopening_status"),
    )
