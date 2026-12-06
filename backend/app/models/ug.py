"""UG (undergraduate) professional-year workflow tables. UG is year-wise (1st-4th Professional; the 4th includes the additional six months) and is kept apart from the
PG/PhD semester model: nothing here is a semester, a GPA, a letter grade or a SAP term."""
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, Index
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

PROFESSIONAL_YEARS = (1, 2, 3, 4)
YEAR_LABELS = {1: "1st Professional", 2: "2nd Professional", 3: "3rd Professional", 4: "4th Professional"}   # the 4th includes the additional six months; there is no 5th year
UG_RESULT_STATUSES = ("compiled", "published")
UG_RESULT_OUTCOMES = ("pass", "withheld")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class UgYearAssignment(Base):
    """A UG student's CURRENT professional year (explicit; never derived from the admission year). One row per student, changed only by an authorised administrator
    (every change is also written to the audit log). No promotion / repeat-year rule exists: an administrator sets the year."""
    __tablename__ = "ams_ug_year_assignments"
    id: Mapped[uuid.UUID]          = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    student_id: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False)
    professional_year: Mapped[int] = mapped_column(Integer, nullable=False)
    remark: Mapped[str | None]     = mapped_column(Text)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime]   = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime]   = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    __table_args__ = (
        UniqueConstraint("student_id", name="uq_ug_year_assignment_student"),
        CheckConstraint("professional_year BETWEEN 1 AND 4", name="ck_ug_year_assignment_year"),
    )


class UgEntryOutcome(Base):
    """The calculated outcome of ONE UG gradesheet entry (a student's course), written when the CoE enters the theory papers. Stored independently of the overall
    professional-year publication status so course-level results stay available for future policy. Values are exact rationals stored to 6 decimal places;
    the pass flags were decided on the EXACT values (never on the rounded ones)."""
    __tablename__ = "ams_ug_entry_outcomes"
    entry_id: Mapped[uuid.UUID]    = mapped_column(UUID(as_uuid=True), ForeignKey("ams_grade_entries.id", ondelete="CASCADE"), primary_key=True)
    internal_20: Mapped[Decimal]   = mapped_column(Numeric(12, 6), nullable=False)
    practical_40: Mapped[Decimal]  = mapped_column(Numeric(12, 6), nullable=False)
    theory_papers_40: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    theory_60: Mapped[Decimal]     = mapped_column(Numeric(12, 6), nullable=False)      # best-two internal (20) + theory papers (40)
    total_100: Mapped[Decimal]     = mapped_column(Numeric(12, 6), nullable=False)
    practical_pass: Mapped[bool]   = mapped_column(Boolean, nullable=False)            # practical >= 20 / 40
    theory_pass: Mapped[bool]      = mapped_column(Boolean, nullable=False)            # theory >= 30 / 60
    course_pass: Mapped[bool]      = mapped_column(Boolean, nullable=False)            # both, independently
    entered_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    computed_at: Mapped[datetime]  = mapped_column(DateTime(timezone=True), default=_now)


class UgYearResult(Base):
    """A UG student's compiled professional-year result (one per student, calendar and professional year). `outcome` is `withheld` when the student failed ANY course
    of the year, else `pass`; `status` is `compiled` or `published` (nothing else exists yet - no supplementary / release statuses)."""
    __tablename__ = "ams_ug_year_results"
    id: Mapped[uuid.UUID]          = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    student_id: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False, index=True)
    program_id: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_programs.id", ondelete="RESTRICT"), nullable=False)
    calendar_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_academic_calendars.id", ondelete="RESTRICT"), nullable=False)
    professional_year: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str]           = mapped_column(String(20), nullable=False)
    status: Mapped[str]            = mapped_column(String(20), nullable=False, default="compiled")
    version: Mapped[int]           = mapped_column(Integer, nullable=False, default=1)
    student_name: Mapped[str | None]  = mapped_column(String(300))
    student_roll: Mapped[str | None]  = mapped_column(String(50))
    program_name: Mapped[str | None]  = mapped_column(String(200))
    academic_year: Mapped[str | None] = mapped_column(String(20))
    compiled_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    compiled_at: Mapped[datetime | None]  = mapped_column(DateTime(timezone=True))
    published_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    published_at: Mapped[datetime | None]  = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime]   = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime]   = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    __table_args__ = (
        UniqueConstraint("student_id", "calendar_id", "professional_year", name="uq_ug_year_result"),
        CheckConstraint("professional_year BETWEEN 1 AND 4", name="ck_ug_year_result_year"),
        CheckConstraint("outcome IN ('pass','withheld')", name="ck_ug_year_result_outcome"),
        CheckConstraint("status IN ('compiled','published')", name="ck_ug_year_result_status"),
    )


class UgYearResultCourse(Base):
    """One course of a professional-year result: a snapshot of the UG outcome (raw component marks and the converted figures)."""
    __tablename__ = "ams_ug_year_result_courses"
    id: Mapped[uuid.UUID]          = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    result_id: Mapped[uuid.UUID]   = mapped_column(UUID(as_uuid=True), ForeignKey("ams_ug_year_results.id", ondelete="CASCADE"), nullable=False, index=True)
    offering_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_course_offerings.id", ondelete="RESTRICT"), nullable=False)
    course_id: Mapped[uuid.UUID]   = mapped_column(UUID(as_uuid=True), ForeignKey("ams_courses.id", ondelete="RESTRICT"), nullable=False)
    gradesheet_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_grade_sheets.id", ondelete="SET NULL"))
    entry_id: Mapped[uuid.UUID | None]      = mapped_column(UUID(as_uuid=True), ForeignKey("ams_grade_entries.id", ondelete="SET NULL"))
    course_number: Mapped[str]     = mapped_column(String(50), nullable=False)
    course_title: Mapped[str]      = mapped_column(String(300), nullable=False)
    marks: Mapped[dict]            = mapped_column(JSONB, nullable=False, default=dict)    # raw component marks as entered (it1..th2) with their maxima
    internal_20: Mapped[Decimal]   = mapped_column(Numeric(12, 6), nullable=False)
    practical_40: Mapped[Decimal]  = mapped_column(Numeric(12, 6), nullable=False)
    theory_papers_40: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    theory_60: Mapped[Decimal]     = mapped_column(Numeric(12, 6), nullable=False)
    total_100: Mapped[Decimal]     = mapped_column(Numeric(12, 6), nullable=False)
    practical_pass: Mapped[bool]   = mapped_column(Boolean, nullable=False)
    theory_pass: Mapped[bool]      = mapped_column(Boolean, nullable=False)
    course_pass: Mapped[bool]      = mapped_column(Boolean, nullable=False)
    sort_order: Mapped[int]        = mapped_column(Integer, default=0)

    __table_args__ = (UniqueConstraint("result_id", "offering_id", name="uq_ug_result_course_offering"), Index("ix_ug_result_course_entry", "entry_id"))
