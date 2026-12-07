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
UG_RESULT_OUTCOMES = ("pass", "withheld", "repeat_year")      # withheld = something is still owed (F supplementary / AB make-up / P course repeat); repeat_year = the whole year is repeated
UG_STATUSES = ("pass", "F", "P", "AB")                          # outcome of one course attempt: statuses, never letter grades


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
    """The outcome of ONE UG gradesheet entry (a student's course attempt), written when the CoE finalises the gradesheet (and when the theory marks complete an entry). `status`
    is `pass`, `F` (failed, or absent without authorisation), `P` (attendance 60% or below) or `AB` (authorised absence). The converted figures exist only when the
    marks were entered (a P / absent entry has none). Values are exact rationals stored to 6 decimal places; the pass flags were decided on the EXACT values."""
    __tablename__ = "ams_ug_entry_outcomes"
    entry_id: Mapped[uuid.UUID]    = mapped_column(UUID(as_uuid=True), ForeignKey("ams_grade_entries.id", ondelete="CASCADE"), primary_key=True)
    status: Mapped[str]            = mapped_column(String(4), nullable=False, default="pass", server_default="pass")
    internal_20: Mapped[Decimal | None]   = mapped_column(Numeric(12, 6))
    practical_40: Mapped[Decimal | None]  = mapped_column(Numeric(12, 6))
    theory_papers_40: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    theory_60: Mapped[Decimal | None]     = mapped_column(Numeric(12, 6))      # best-two internal (20) + theory papers (40)
    total_100: Mapped[Decimal | None]     = mapped_column(Numeric(12, 6))
    percent: Mapped[Decimal | None]       = mapped_column(Numeric(5, 2))       # total / 100 x 100, rounded half-up to 2 dp
    grade_point: Mapped[Decimal | None]   = mapped_column(Numeric(6, 3))       # percent / 10 truncated to 3 dp; 0 for F; none for P / AB
    practical_pass: Mapped[bool | None]   = mapped_column(Boolean)             # practical >= the teacher-chosen pass proportion of 40 (default 20 / 40)
    theory_pass: Mapped[bool | None]      = mapped_column(Boolean)             # theory >= 30 / 60
    course_pass: Mapped[bool | None]      = mapped_column(Boolean)             # both, independently
    entered_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    computed_at: Mapped[datetime]  = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (CheckConstraint("status IN ('pass','F','P','AB')", name="ck_ug_outcome_status"),)


class UgYearResult(Base):
    """A UG student's compiled professional-year result (one per student, calendar and professional year). `outcome` is `pass` (every course passed), `withheld` (a P / F / AB is still
    to be cleared) or `repeat_year`; `status` is `compiled` or `published`. A recompile (a supplementary / make-up / repeat was finalised) bumps `version` and keeps the old one in
    `ams_ug_year_result_versions`."""
    __tablename__ = "ams_ug_year_results"
    id: Mapped[uuid.UUID]          = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    student_id: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False, index=True)
    program_id: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_programs.id", ondelete="RESTRICT"), nullable=False)
    calendar_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_academic_calendars.id", ondelete="RESTRICT"), nullable=False)
    professional_year: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str]           = mapped_column(String(20), nullable=False)
    status: Mapped[str]            = mapped_column(String(20), nullable=False, default="compiled")
    version: Mapped[int]           = mapped_column(Integer, nullable=False, default=1)
    # Professional-year GPA = sum(grade point x credits) / sum(credits); only when every course passed (`app.core.ug_rules.gpa_applicable`). The CGPA is never stored: it is the
    # simple average of the PUBLISHED year GPAs and is read from them.
    gpa: Mapped[Decimal | None]    = mapped_column(Numeric(12, 6))
    total_credits: Mapped[Decimal | None]       = mapped_column(Numeric(8, 2))
    total_credit_points: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    obligations: Mapped[list]      = mapped_column(JSONB, nullable=False, default=list, server_default="[]")   # what the student still owes when this result was compiled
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
        CheckConstraint("outcome IN ('pass','withheld','repeat_year')", name="ck_ug_year_result_outcome"),
        CheckConstraint("status IN ('compiled','published')", name="ck_ug_year_result_status"),
    )


class UgYearResultCourse(Base):
    """One course of a professional-year result: a snapshot of the UG outcome (raw component marks, the converted figures, the status and the grade point). A line may belong
    to an earlier academic year than its result (a repeated P course keeps the passing attempt; the original attempt stays in its own year's result)."""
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
    status: Mapped[str]            = mapped_column(String(4), nullable=False, default="pass", server_default="pass")
    internal_20: Mapped[Decimal | None]   = mapped_column(Numeric(12, 6))
    practical_40: Mapped[Decimal | None]  = mapped_column(Numeric(12, 6))
    theory_papers_40: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    theory_60: Mapped[Decimal | None]     = mapped_column(Numeric(12, 6))
    total_100: Mapped[Decimal | None]     = mapped_column(Numeric(12, 6))
    percent: Mapped[Decimal | None]       = mapped_column(Numeric(5, 2))
    grade_point: Mapped[Decimal | None]   = mapped_column(Numeric(6, 3))
    credits: Mapped[Decimal | None]       = mapped_column(Numeric(6, 2))
    credit_points: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    practical_pass: Mapped[bool | None]   = mapped_column(Boolean)
    theory_pass: Mapped[bool | None]      = mapped_column(Boolean)
    course_pass: Mapped[bool | None]      = mapped_column(Boolean)
    attempt_kind: Mapped[str]      = mapped_column(String(10), nullable=False, default="new", server_default="new")      # the gradesheet type that produced it: new / revised / make_up
    attempt_no: Mapped[int]        = mapped_column(Integer, nullable=False, default=1, server_default="1")                  # 2+ = the student took this course in an earlier academic year too (P repeat / year repeat)
    calendar_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_academic_calendars.id", ondelete="RESTRICT"))   # the academic year of THIS attempt
    sort_order: Mapped[int]        = mapped_column(Integer, default=0)

    __table_args__ = (UniqueConstraint("result_id", "offering_id", name="uq_ug_result_course_offering"), Index("ix_ug_result_course_entry", "entry_id"),
                      CheckConstraint("status IN ('pass','F','P','AB')", name="ck_ug_result_course_status"))


class UgYearResultVersion(Base):
    """Every superseded version of a professional-year result (kept when a supplementary / make-up / repeat makes the CoE recompile it): nothing is ever overwritten."""
    __tablename__ = "ams_ug_year_result_versions"
    id: Mapped[uuid.UUID]          = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    result_id: Mapped[uuid.UUID]   = mapped_column(UUID(as_uuid=True), ForeignKey("ams_ug_year_results.id", ondelete="CASCADE"), nullable=False, index=True)
    version: Mapped[int]           = mapped_column(Integer, nullable=False)
    outcome: Mapped[str]           = mapped_column(String(20), nullable=False)
    status: Mapped[str]            = mapped_column(String(20), nullable=False)
    gpa: Mapped[Decimal | None]    = mapped_column(Numeric(12, 6))
    snapshot: Mapped[dict]         = mapped_column(JSONB, nullable=False, default=dict)       # the course lines and obligations of that version
    compiled_at: Mapped[datetime | None]  = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (UniqueConstraint("result_id", "version", name="uq_ug_result_version"),)
