import uuid
from datetime import datetime, timezone
from sqlalchemy import String, Boolean, DateTime, ForeignKey, Text, Integer, Float, UniqueConstraint, CheckConstraint, Index, func, text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import UUID
from app.db.base import Base


class Course(Base):
    __tablename__ = "ams_courses"
    id: Mapped[uuid.UUID]       = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Course-code uniqueness history (do not reintroduce a DB constraint
    # here without re-reading this):
    #   - originally `unique=True` (globally unique) — wrong: blocked two
    #     different departments from ever sharing a code.
    #   - migration 0019 replaced that with UNIQUE(department_id,
    #     course_number) — also wrong: real AVFU data legitimately has the
    #     SAME department reuse a code across genuinely different courses
    #     (e.g. "RES101" for both "Research (Semester II)" and "Research
    #     (Semester IV)").
    #   - migration 0020 removed that composite constraint entirely.
    # `course_number` is now NOT unique in any scope at the database level.
    # `Course.id` is the sole technical identity for a course — nothing may
    # look a course up "by code" and assume at most one result. Genuine
    # duplicate-course detection (same department + same code + same
    # NORMALIZED title) is an application-level concern — see
    # `app.api.v1.endpoints.courses`'s `_normalize_title` and the
    # duplicate-checking logic in `create_course`/`update_course`/
    # `_validate_course_bulk_rows` — deliberately not a DB constraint,
    # since title is human-entered text needing normalization a portable
    # unique index can't express.
    course_number: Mapped[str]  = mapped_column(String(50), nullable=False)
    title: Mapped[str]          = mapped_column(String(300), nullable=False)
    department_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_departments.id"))
    # Credit structure: theory + practical  (e.g. 2+0, 1+1, 0+2)
    credit_theory: Mapped[int]     = mapped_column(Integer, default=0)
    credit_practical: Mapped[int]  = mapped_column(Integer, default=0)
    # course_type derived from credits but stored for quick filter
    course_type: Mapped[str]    = mapped_column(String(20), default="theory")  # theory / practical / both
    # Confirmed HOD "Course Type" (BUSINESS_LOGIC.md L.2/M.1, Rule 21) — a
    # pedagogical/administrative category, DELIBERATELY a separate field from
    # `course_type` above (which remains theory/practical/both, unchanged, to
    # avoid corrupting its existing derivation/meaning). Nullable: existing rows
    # predate this field. Values: optional / core / compulsory / research /
    # seminar / deficiency / bridge / prerequisite / mandatory_mba.
    category: Mapped[str | None] = mapped_column(String(30))
    # Confirmed HOD "Credit Type" (BUSINESS_LOGIC.md L.2, Rule 22). Nullable for
    # the same reason. Values: credit / non_credit.
    credit_type: Mapped[str | None] = mapped_column(String(20))
    # NCC (UG only, migration 0086): a UG non-credit course whose US does not block progression; it stays an outstanding obligation until cleared and must be
    # cleared before internship. Only meaningful through a UG offering (professional years 1-3); never read by PG/PhD code.
    is_ncc: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    program_level: Mapped[str]  = mapped_column(String(20), default="UG")      # UG / PG / PhD
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str]         = mapped_column(String(20), default="active")  # active / inactive / archived
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    department: Mapped["Department | None"] = relationship("Department", foreign_keys=[department_id])
    offerings: Mapped[list["CourseOffering"]] = relationship("CourseOffering", back_populates="course")

    @property
    def total_credits(self) -> int:
        return self.credit_theory + self.credit_practical

    @property
    def credit_structure(self) -> str:
        return f"{self.credit_theory}+{self.credit_practical}"


class CourseAvailability(Base):
    """Cross-department course accessibility (course-availability task) —
    deliberately SEPARATE from `Course.department_id` (the course's actual/
    owning department, unchanged by this model) and from `CourseOffering`
    (a semester-specific teaching assignment, also unchanged/untouched by this
    task). This table answers only "which OTHER departments' students may
    see/select this course for standing curriculum-planning purposes (e.g.
    PPW)" — a receiving department's HOD manages rows where
    `department_id == their own department`; the owning department's course
    record itself is never modified by an availability grant. A course is
    always implicitly available to its own owning department without a row
    here — do not create a redundant self-referential row."""
    __tablename__ = "ams_course_availability"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    course_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_courses.id", ondelete="CASCADE"))
    department_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_departments.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    __table_args__ = (UniqueConstraint("course_id", "department_id", name="uq_course_availability"),)

    course: Mapped["Course"] = relationship("Course", foreign_keys=[course_id])
    department: Mapped["Department"] = relationship("Department", foreign_keys=[department_id])


class CourseOffering(Base):
    __tablename__ = "ams_course_offerings"
    id: Mapped[uuid.UUID]          = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    calendar_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_academic_calendars.id"))
    semester_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_semesters.id"))
    course_id: Mapped[uuid.UUID]   = mapped_column(UUID(as_uuid=True), ForeignKey("ams_courses.id"))
    department_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_departments.id"))
    max_enrollment: Mapped[int]    = mapped_column(Integer, default=60)
    section: Mapped[str | None]    = mapped_column(String(20))   # A / B / C
    practical_group: Mapped[str | None] = mapped_column(String(20))  # G1 / G2
    # Research Course assignment-strategy task (this revision) — an
    # OFFERING-LEVEL property, deliberately NOT on `Course`: the same
    # Research-category course may be offered in one context as
    # "major_advisor" and in another as "external_examiner" (confirmed
    # requirement). NULL for every non-Research-category offering (enforced
    # in the endpoint layer — see courses.py's `create_offering`/
    # `update_offering`, never a DB CHECK, since that would require a
    # cross-table lookup at the Course this offering references). Never
    # stores a specific faculty/examiner id — see `app.core.research_
    # assignment` for why: the actual Major Advisor/examiner is always
    # STUDENT-specific, resolved per enrollment, never offering-wide.
    research_assignment_type: Mapped[str | None] = mapped_column(String(20))  # major_advisor / external_examiner
    # UG workflow - an offering is a UG offering exactly when `professional_year` is set (then `ug_program_id` is set too; a DB CHECK keeps the two together).
    # UG is year-wise: the offering targets ONE UG programme and ONE professional year (1-4); it is never tied to an odd/even semester (its `semester_id` points at the
    # calendar's UG session container row, `Semester.sem_type = 'ug'`). Students are enrolled automatically (app.core.ug_enrollment), never by selection.
    professional_year: Mapped[int | None] = mapped_column(Integer)
    ug_program_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_programs.id", ondelete="RESTRICT"))
    status: Mapped[str]            = mapped_column(String(20), default="draft")  # draft / published / closed
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id"))
    created_at: Mapped[datetime]   = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime]   = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        UniqueConstraint("semester_id", "course_id", "department_id", "section", name="uq_offering_section"),
        CheckConstraint("(professional_year IS NULL) = (ug_program_id IS NULL)", name="ck_offering_ug_together"),
        CheckConstraint("professional_year IS NULL OR professional_year BETWEEN 1 AND 4", name="ck_offering_ug_year"),
        Index("uq_offering_ug_course_section", "calendar_id", "ug_program_id", "professional_year", "course_id", text("coalesce(section, '')"), unique=True, postgresql_where=text("professional_year IS NOT NULL")),
    )

    calendar: Mapped["AcademicCalendar"] = relationship("AcademicCalendar", foreign_keys=[calendar_id])
    semester: Mapped["Semester"] = relationship("Semester", back_populates="offerings")
    course: Mapped["Course"] = relationship("Course", back_populates="offerings")
    department: Mapped["Department | None"] = relationship("Department", foreign_keys=[department_id])
    faculty_assignments: Mapped[list["OfferingFaculty"]] = relationship("OfferingFaculty", back_populates="offering", cascade="all, delete-orphan")
    enrollments: Mapped[list["StudentEnrollment"]] = relationship("StudentEnrollment", back_populates="offering")
    grade_sheets: Mapped[list["GradeSheet"]] = relationship("GradeSheet", back_populates="offering")


class OfferingFaculty(Base):
    __tablename__ = "ams_offering_faculty"
    id: Mapped[uuid.UUID]          = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    offering_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("ams_course_offerings.id", ondelete="CASCADE"))
    faculty_id: Mapped[uuid.UUID]  = mapped_column(UUID(as_uuid=True), ForeignKey("ams_users.id"))
    role: Mapped[str]              = mapped_column(String(20), default="primary")  # primary / secondary
    assigned_at: Mapped[datetime]  = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    __table_args__ = (UniqueConstraint("offering_id", "faculty_id", name="uq_offering_faculty"),)

    offering: Mapped["CourseOffering"] = relationship("CourseOffering", back_populates="faculty_assignments")
    faculty: Mapped["User"] = relationship("User", foreign_keys=[faculty_id])


# Avoid circular imports
from app.models.user import Department, User  # noqa: E402
from app.models.academic import AcademicCalendar, Semester  # noqa: E402
from app.models.enrollment import StudentEnrollment  # noqa: E402
from app.models.grading import GradeSheet  # noqa: E402
