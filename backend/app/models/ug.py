"""UG (undergraduate) professional-year workflow tables. UG is year-wise (1st-4th Professional; the 4th includes the additional six months) and is kept apart from the
PG/PhD semester model: nothing here is a semester, a GPA, a letter grade or a SAP term."""
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, Index, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

PROFESSIONAL_YEARS = (1, 2, 3, 4)
YEAR_LABELS = {1: "1st Professional", 2: "2nd Professional", 3: "3rd Professional", 4: "4th Professional"}   # the 4th includes the additional six months; there is no 5th year
UG_RESULT_STATUSES = ("compiled", "published")
UG_RESULT_OUTCOMES = ("pass", "withheld", "repeat_year")      # withheld = something is still owed (F supplementary / AB make-up / P course repeat); repeat_year = the whole year is repeated
UG_STATUSES = ("pass", "F", "P", "AB", "S", "US")              # outcome of one course attempt: statuses, never letter grades (S / US: non-credit courses, migration 0086)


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

    __table_args__ = (CheckConstraint("status IN ('pass','F','P','AB','S','US')", name="ck_ug_outcome_status"),)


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
    # Moderation (migration 0084): the grace ACTUALLY applied to this line at compilation (after the component cap) and the approved proposal it came from. The
    # converted figures above are the moderated ones; the original marks stay in the gradesheet and in ams_ug_entry_outcomes.
    grace_theory: Mapped[Decimal | None]    = mapped_column(Numeric(5, 2))
    grace_practical: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    moderation_proposal_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_ug_moderation_proposals.id", ondelete="RESTRICT"))
    ncc: Mapped[bool]              = mapped_column(Boolean, nullable=False, default=False, server_default="false")   # an NCC line (its US is an outstanding NCC obligation)

    __table_args__ = (UniqueConstraint("result_id", "offering_id", name="uq_ug_result_course_offering"), Index("ix_ug_result_course_entry", "entry_id"),
                      CheckConstraint("status IN ('pass','F','P','AB','S','US')", name="ck_ug_result_course_status"))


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


# ── Moderation (migration 0084) ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

MODERATION_COMPONENTS = ("theory", "practical")
PROPOSAL_STATUSES = ("pending_review", "pending_dean", "approved", "rejected", "withdrawn", "superseded")
IN_FLIGHT = ("pending_review", "pending_dean")


class UgModerationCommittee(Base):
    """The moderation committee of ONE professional-year batch (academic year x UG programme x professional year): the UG Dean (chair, final approval) and two faculty
    members chosen by the Incharge Academic Cell (UG). `grace_limit` is the cumulative grace allowed for the batch, copied from the setting when the committee is created
    so a later change of the setting never alters a past decision. `status`: open -> moderated (the Dean approved a proposal, with grace or with zero grace)."""
    __tablename__ = "ams_ug_moderation_committees"
    id: Mapped[uuid.UUID]          = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    calendar_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_academic_calendars.id", ondelete="RESTRICT"), nullable=False)
    program_id: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_programs.id", ondelete="RESTRICT"), nullable=False)
    professional_year: Mapped[int] = mapped_column(Integer, nullable=False)
    college_id: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_colleges.id", ondelete="RESTRICT"), nullable=False)    # the batch is per college (migration 0089)
    dean_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))     # the Dean when the committee was formed
    grace_limit: Mapped[Decimal]   = mapped_column(Numeric(5, 2), nullable=False)
    status: Mapped[str]            = mapped_column(String(20), nullable=False, default="open", server_default="open")
    moderated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime]   = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (
        UniqueConstraint("calendar_id", "program_id", "professional_year", "college_id", name="uq_ug_moderation_committee_batch"),
        CheckConstraint("professional_year BETWEEN 1 AND 4", name="ck_ug_moderation_committee_year"),
        CheckConstraint("status IN ('open','moderated')", name="ck_ug_moderation_committee_status"),
        CheckConstraint("grace_limit >= 0", name="ck_ug_moderation_committee_limit"),
    )


class UgBatchReview(Base):
    """Where a compiled professional-year BATCH (academic year x UG programme x professional year) stands between the CoE and the moderation committee. No row = the batch
    is still with the CoE (never forwarded). `with_incharge`: the CoE forwarded it and the Incharge Academic Cell (UG) decides; `in_moderation`: the Incharge sent it to the
    moderation committee (the committee flow then decides publication); `cleared`: the Incharge returned it without moderation and the CoE may publish; `recall_requested`:
    the Incharge asked the CoE to take a cleared batch back (before anything is published) and the CoE accepts (-> with_incharge) or rejects (-> cleared). Every change is
    written to the audit log (entity `ug_batch_review`), which is the history shown to the people in the chain."""
    __tablename__ = "ams_ug_batch_reviews"
    id: Mapped[uuid.UUID]          = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    calendar_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_academic_calendars.id", ondelete="CASCADE"), nullable=False)
    program_id: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_programs.id", ondelete="CASCADE"), nullable=False)
    professional_year: Mapped[int] = mapped_column(Integer, nullable=False)
    college_id: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_colleges.id", ondelete="RESTRICT"), nullable=False)    # the batch is per college (migration 0089)
    state: Mapped[str]             = mapped_column(String(20), nullable=False)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime]   = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime]   = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    __table_args__ = (
        UniqueConstraint("calendar_id", "program_id", "professional_year", "college_id", name="uq_ug_batch_review_batch"),
        CheckConstraint("professional_year BETWEEN 1 AND 4", name="ck_ug_batch_review_year"),
        CheckConstraint("state IN ('with_incharge','in_moderation','cleared','recall_requested')", name="ck_ug_batch_review_state"),
    )


class UgModerationMember(Base):
    """A committee seat: 1 = Professor 1 (proposes), 2 = Professor 2 (approves). A replaced member is end-dated, never deleted (membership history)."""
    __tablename__ = "ams_ug_moderation_members"
    id: Mapped[uuid.UUID]           = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    committee_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_ug_moderation_committees.id", ondelete="CASCADE"), nullable=False, index=True)
    faculty_id: Mapped[uuid.UUID]   = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False)
    seat: Mapped[int]               = mapped_column(Integer, nullable=False)
    appointed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    appointed_at: Mapped[datetime]  = mapped_column(DateTime(timezone=True), default=_now)
    removed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    removed_reason: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("seat IN (1, 2)", name="ck_ug_moderation_member_seat"),
        Index("uq_ug_moderation_member_seat", "committee_id", "seat", unique=True, postgresql_where=text("removed_at IS NULL")),
        Index("uq_ug_moderation_member_person", "committee_id", "faculty_id", unique=True, postgresql_where=text("removed_at IS NULL")),
    )


class UgModerationProposal(Base):
    """A moderation proposal: grace for ONE course (`offering_id`) and ONE component (theory = converted /60, practical = converted /40) of the batch, or `no_grace`
    (the committee moderates with zero grace; a remark is then mandatory). Professor 1 proposes -> Professor 2 approves -> the Dean approves. At most one proposal in
    flight and one approved per committee (partial unique indexes); a later approved proposal SUPERSEDES the earlier one. Nothing is ever deleted."""
    __tablename__ = "ams_ug_moderation_proposals"
    id: Mapped[uuid.UUID]           = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    committee_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_ug_moderation_committees.id", ondelete="CASCADE"), nullable=False, index=True)
    number: Mapped[int]             = mapped_column(Integer, nullable=False)
    no_grace: Mapped[bool]          = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    offering_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_course_offerings.id", ondelete="RESTRICT"))
    component: Mapped[str | None]   = mapped_column(String(10))
    marks: Mapped[Decimal]          = mapped_column(Numeric(5, 2), nullable=False, default=Decimal(0))
    status: Mapped[str]             = mapped_column(String(20), nullable=False, default="pending_review")
    proposed_by: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False)
    proposed_at: Mapped[datetime]   = mapped_column(DateTime(timezone=True), default=_now)
    remark: Mapped[str | None]      = mapped_column(Text)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    reviewed_at: Mapped[datetime | None]  = mapped_column(DateTime(timezone=True))
    review_remark: Mapped[str | None]     = mapped_column(Text)
    dean_by: Mapped[uuid.UUID | None]     = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    dean_at: Mapped[datetime | None]      = mapped_column(DateTime(timezone=True))
    dean_remark: Mapped[str | None]       = mapped_column(Text)
    closed_by: Mapped[uuid.UUID | None]   = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))   # withdrawn / superseded by
    closed_at: Mapped[datetime | None]    = mapped_column(DateTime(timezone=True))
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_ug_moderation_proposals.id", ondelete="RESTRICT"))

    __table_args__ = (
        UniqueConstraint("committee_id", "number", name="uq_ug_moderation_proposal_number"),
        CheckConstraint("status IN ('pending_review','pending_dean','approved','rejected','withdrawn','superseded')", name="ck_ug_moderation_proposal_status"),
        CheckConstraint("(no_grace AND offering_id IS NULL AND component IS NULL AND marks = 0 AND remark IS NOT NULL AND length(btrim(remark)) > 0) OR "
                        "(NOT no_grace AND offering_id IS NOT NULL AND component IN ('theory','practical') AND marks > 0)", name="ck_ug_moderation_proposal_shape"),
        CheckConstraint("reviewed_by IS NULL OR reviewed_by <> proposed_by", name="ck_ug_moderation_proposal_reviewer"),
        Index("uq_ug_moderation_proposal_in_flight", "committee_id", unique=True, postgresql_where=text("status IN ('pending_review','pending_dean')")),
        Index("uq_ug_moderation_proposal_approved", "committee_id", unique=True, postgresql_where=text("status = 'approved'")),
    )


# ── Whole-year repeat limits (migration 0085) ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

class UgRepeatOverride(Base):
    """A Super Admin override of a whole-year repeat limit for ONE student: `scope` = 'year' (that professional year, `professional_year` set) or 'lifecycle'. It ADDS
    `additional_repeats` to the allowance; it never edits or resets the derived repeat count. Revoking end-dates it (never deleted)."""
    __tablename__ = "ams_ug_repeat_overrides"
    id: Mapped[uuid.UUID]          = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    student_id: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False, index=True)
    scope: Mapped[str]             = mapped_column(String(10), nullable=False)
    professional_year: Mapped[int | None] = mapped_column(Integer)
    additional_repeats: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    reason: Mapped[str]            = mapped_column(Text, nullable=False)
    authorised_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False)
    authorised_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    revoked_at: Mapped[datetime | None]  = mapped_column(DateTime(timezone=True))
    revoke_reason: Mapped[str | None]    = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("(scope = 'year' AND professional_year BETWEEN 1 AND 4) OR (scope = 'lifecycle' AND professional_year IS NULL)", name="ck_ug_repeat_override_scope"),
        CheckConstraint("additional_repeats > 0", name="ck_ug_repeat_override_positive"),
        CheckConstraint("length(btrim(reason)) >= 10", name="ck_ug_repeat_override_reason"),
    )


# ── VCC internship and the final consolidated result (migration 0086) ──────────────────────────────────────────────────────────────────────────────────────────────

INTERNSHIP_BATCH_STATUSES = ("with_vcc", "submitted", "compiled", "published")


class UgInternshipBatch(Base):
    """An internship batch of ONE UG programme, forwarded by the CoE to the VCC Director as the internship nears completion. with_vcc -> (Director submits) submitted ->
    (CoE compiles) compiled -> (CoE publishes) published. The CoE may return a submitted batch to the Director (back to with_vcc)."""
    __tablename__ = "ams_ug_internship_batches"
    id: Mapped[uuid.UUID]          = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    program_id: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_programs.id", ondelete="RESTRICT"), nullable=False)
    calendar_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_academic_calendars.id", ondelete="RESTRICT"), nullable=False)
    title: Mapped[str | None]      = mapped_column(String(200))
    status: Mapped[str]            = mapped_column(String(20), nullable=False, default="with_vcc")
    version: Mapped[int]           = mapped_column(Integer, nullable=False, default=1)
    forwarded_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    forwarded_at: Mapped[datetime | None]  = mapped_column(DateTime(timezone=True))
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    submitted_at: Mapped[datetime | None]  = mapped_column(DateTime(timezone=True))
    returned_remark: Mapped[str | None]    = mapped_column(Text)
    compiled_by: Mapped[uuid.UUID | None]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    compiled_at: Mapped[datetime | None]   = mapped_column(DateTime(timezone=True))
    published_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    published_at: Mapped[datetime | None]  = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime]   = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (CheckConstraint("status IN ('with_vcc','submitted','compiled','published')", name="ck_ug_internship_batch_status"),)


class UgInternshipRecord(Base):
    """One student's internship attempt in a batch: attempt 1 = the internship year, attempt 2 = the ONE additional year after a US. A third attempt is impossible
    (CHECK): a second US leaves the student `internship_unresolved` pending an AVFU decision. `result`: S / US / NULL (not yet entered)."""
    __tablename__ = "ams_ug_internship_records"
    id: Mapped[uuid.UUID]          = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID]    = mapped_column(UUID(as_uuid=True), ForeignKey("ams_ug_internship_batches.id", ondelete="RESTRICT"), nullable=False, index=True)
    student_id: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False, index=True)
    attempt_no: Mapped[int]        = mapped_column(Integer, nullable=False, default=1)
    result: Mapped[str | None]     = mapped_column(String(2))
    remark: Mapped[str | None]     = mapped_column(Text)
    entered_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    entered_at: Mapped[datetime | None]  = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime]   = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (
        UniqueConstraint("batch_id", "student_id", name="uq_ug_internship_record_batch_student"),
        UniqueConstraint("student_id", "attempt_no", name="uq_ug_internship_record_attempt"),
        CheckConstraint("attempt_no IN (1, 2)", name="ck_ug_internship_record_attempt"),
        CheckConstraint("result IS NULL OR result IN ('S','US')", name="ck_ug_internship_record_result"),
    )


class UgInternshipRecordVersion(Base):
    """A superseded internship result (a published batch re-opened and changed): nothing is overwritten without a trace."""
    __tablename__ = "ams_ug_internship_record_versions"
    id: Mapped[uuid.UUID]          = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    record_id: Mapped[uuid.UUID]   = mapped_column(UUID(as_uuid=True), ForeignKey("ams_ug_internship_records.id", ondelete="CASCADE"), nullable=False, index=True)
    batch_version: Mapped[int]     = mapped_column(Integer, nullable=False)
    result: Mapped[str | None]     = mapped_column(String(2))
    remark: Mapped[str | None]     = mapped_column(Text)
    entered_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    entered_at: Mapped[datetime | None]  = mapped_column(DateTime(timezone=True))
    superseded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class UgFinalResult(Base):
    """The FINAL consolidated UG result of a student (four professional years + the internship), compiled and published by the CoE with the internship batch. The
    professional-year results stay separate and unchanged; `snapshot` records what was consolidated. `internship_status`: completed (S) / repeat_internship (first US) /
    internship_unresolved (second US, pending an AVFU decision - never 'complete', never 'failed')."""
    __tablename__ = "ams_ug_final_results"
    id: Mapped[uuid.UUID]          = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    student_id: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False)
    batch_id: Mapped[uuid.UUID]    = mapped_column(UUID(as_uuid=True), ForeignKey("ams_ug_internship_batches.id", ondelete="RESTRICT"), nullable=False)
    record_id: Mapped[uuid.UUID]   = mapped_column(UUID(as_uuid=True), ForeignKey("ams_ug_internship_records.id", ondelete="RESTRICT"), nullable=False)
    internship_status: Mapped[str] = mapped_column(String(30), nullable=False)
    status: Mapped[str]            = mapped_column(String(20), nullable=False, default="compiled")
    cgpa: Mapped[Decimal | None]   = mapped_column(Numeric(12, 6))
    snapshot: Mapped[dict]         = mapped_column(JSONB, nullable=False, default=dict)
    compiled_by: Mapped[uuid.UUID | None]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    compiled_at: Mapped[datetime | None]   = mapped_column(DateTime(timezone=True))
    published_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id", ondelete="RESTRICT"))
    published_at: Mapped[datetime | None]  = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("record_id", name="uq_ug_final_result_record"),
        CheckConstraint("status IN ('compiled','published')", name="ck_ug_final_result_status"),
        CheckConstraint("internship_status IN ('completed','repeat_internship','internship_unresolved')", name="ck_ug_final_result_internship"),
    )
