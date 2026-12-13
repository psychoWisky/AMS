"""Super Admin Students management (BUSINESS_LOGIC.md section AA).

There is no separate Student table: a student is a `User` (see
`app.core.dependencies.student_user_clause`). This router is the ONLY place a
Super Admin lists and edits students — they are deliberately excluded from the
generic user directory (`GET /auth/users`). Every endpoint here is SUPER_ADMIN-
only; no other role gets the global student list.

What a student's fields really are (nothing is duplicated or invented):
  * identity / profile — columns on `User`: names, email, `student_roll`,
    mobile, date of birth, gender, blood group, father's name, ABC ID, address.
  * academic placement — `User.program_id` (Programme), `User.department_id`
    (the student's own Department, authoritative for students) and the College.
    College is independent of Department (section T.5). `User.college_id` is the
    student's college and the only source used here: Orientation copies the
    candidate's college onto the account when it is created (migration
    0023_backfill_student_college did the same for accounts issued earlier), and
    the Orientation candidate's own college is never consulted afterwards.
  * Academic Year — `User.academic_year_id`, the student's explicitly assigned
    AcademicCalendar (the Super Admin-managed master behind `/academic/calendars`).
    Nullable (unassigned is valid) and edited here. It is a separate field from
    `User.admission_year` (an integer read by PPW / research) and from the
    Orientation candidate's free-text label; none is derived from another.
  * Semester is NOT stored on the student: the Semester filter and the "latest
    semester" column are derived from Course Registrations and Enrollments,
    which this router never rewrites (they change by registering/enrolling).
"""
from datetime import date, datetime, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import false, select, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.endpoints.departments import validate_program_department_pair
from app.core.super_admin_guard import count_other_active_super_admins, is_active_super_admin, lock_actor_and_target
from app.core import profile_fields as pf
from app.core.dependencies import require_roles, student_user_clause
from app.core.student_scope import INCHARGE_SCOPE_ROLES, incharge_scope_clause, incharge_scopes_held
from app.db.base import get_db
from app.models.academic import AcademicCalendar, Semester
from app.models.course import CourseOffering
from app.models.enrollment import CourseRegistration, StudentEnrollment
from app.models.orientation import OrientationCandidate
from app.models.audit import AuditLog
from app.core.roll_number import canonical_roll_error, find_numeric_equivalent, register_manual_roll
from app.models.user import DEAN_ROLES, College, CollegeProgram, Department, Program, User, UserRole
from app.core.profile_fields import blank_to_none, is_blank

router = APIRouter(prefix="/students", tags=["Students"])

_MANAGE_ROLES = (UserRole.SUPER_ADMIN,)
# All Student Details (BUSINESS_LOGIC.md AU, 2026-11-27) — read-only bulk access for more roles, each scoped:
# VC / DPGS / Registrar / Controller of Examinations: all students; Incharge Academic Cell: their programme scope;
# HOD: their own department. Faculty: students on whose Advisory Committee they sit, until the student is withdrawn.
_GLOBAL_LIST_ROLES = (UserRole.SUPER_ADMIN, UserRole.VICE_CHANCELLOR, UserRole.DPGS, UserRole.REGISTRAR, UserRole.CONTROLLER_OF_EXAMINATION)
_LIST_ROLES = (*_GLOBAL_LIST_ROLES, *INCHARGE_SCOPE_ROLES, *DEAN_ROLES, UserRole.HOD, UserRole.FACULTY)
_WITHDRAW_ROLES = (*INCHARGE_SCOPE_ROLES, UserRole.HOD)
# Personal fields (mobile, DOB, address, father's name, blood group) — AU.4. ABC ID is never shown to anyone but the student.
_PERSONAL_ROLES = (UserRole.SUPER_ADMIN, UserRole.VICE_CHANCELLOR, UserRole.DPGS, *INCHARGE_SCOPE_ROLES, *DEAN_ROLES, UserRole.HOD)
_PERSONAL_FIELDS = ("mobile", "date_of_birth", "blood_group", "father_name", "address")


async def _scope_conditions(user: User, db: AsyncSession) -> list:
    """Which students the caller may list / open (AU.1). Fails closed (no rows) for an HOD without an active
    department or an Incharge whose scopes match no Programme."""
    if user.active_role in _GLOBAL_LIST_ROLES:
        return []
    if user.active_role in INCHARGE_SCOPE_ROLES:
        return [User.program_id.in_(select(Program.id).where(incharge_scope_clause(incharge_scopes_held(user))))]
    if user.active_role in DEAN_ROLES:      # a Dean sees the students of their own college (the college chosen when the role was granted)
        a = getattr(user, "active_role_assignment", None)
        return [User.college_id == a.college_id] if a is not None and a.college_id else [false()]
    if user.active_role == UserRole.HOD and user.active_department_id:
        # UG students belong to a college, not a department: an HOD sees them in the separate UG section (GET /ug/department/students, students enrolled in
        # the department's UG offerings), so a legacy UG row that still carries a department is never listed here as well. PG/PhD unchanged.
        return [User.department_id == user.active_department_id,
                or_(User.program_id.is_(None), User.program_id.notin_(select(Program.id).where(Program.level == "UG")))]
    if user.active_role == UserRole.FACULTY:
        from app.models.research import AdvisoryCommittee, CommitteeMember
        return [User.withdrawn_at.is_(None), User.id.in_(
            select(AdvisoryCommittee.student_id).join(CommitteeMember, CommitteeMember.committee_id == AdvisoryCommittee.id)
            .where(CommitteeMember.faculty_id == user.id, CommitteeMember.accepted == True))]  # noqa: E712
    return [false()]


def _for_viewer(row: dict, user: User) -> dict:
    if user.active_role not in _PERSONAL_ROLES:
        for k in _PERSONAL_FIELDS:
            row[k] = None
    if user.active_role != UserRole.SUPER_ADMIN:
        row.pop("must_change_password", None)
    return row


class StudentUpdate(BaseModel):
    """PATCH body — only fields actually sent are applied. Optional profile
    fields may be cleared with null/blank; the fields a student cannot exist
    without (name, email, roll number, programme, department, status) may be
    replaced but never cleared (422)."""
    email: Optional[EmailStr] = None
    first_name: Optional[str] = Field(None, max_length=100)
    middle_name: Optional[str] = Field(None, max_length=100)
    last_name: Optional[str] = Field(None, max_length=100)
    student_roll: Optional[str] = Field(None, max_length=50)
    # Required (server-side) whenever `student_roll` actually changes: why a roll number is
    # being corrected. Not a User column — it goes only into the audit trail.
    student_roll_reason: Optional[str] = Field(None, max_length=500)
    mobile: Optional[str] = None
    date_of_birth: Optional[date] = None
    gender: Optional[str] = None
    blood_group: Optional[str] = None
    father_name: Optional[str] = Field(None, max_length=200)
    # ABC ID is a student-only, student-viewable-only identifier: Super Admin
    # (and no other role) may view or edit it through this endpoint — only
    # the student themselves, via their own self-service profile (PATCH
    # /auth/me), may see or set it.
    address: Optional[str] = None
    admission_year: Optional[int] = Field(None, ge=1950, le=2100)
    program_id: Optional[UUID] = None
    department_id: Optional[UUID] = None
    college_id: Optional[UUID] = None
    academic_year_id: Optional[UUID] = None
    is_active: Optional[bool] = None

    @field_validator("email", "program_id", "is_active", mode="before")   # department_id: may be cleared for a UG student only (checked in update_student)
    @classmethod
    def _required_not_null(cls, v):
        if v is None:
            raise ValueError("This field cannot be cleared.")
        return v

    @field_validator("first_name", "last_name", "student_roll", mode="before")
    @classmethod
    def _required_text(cls, v):
        if v is None or not isinstance(v, str) or is_blank(v):
            raise ValueError("This field is required and cannot be blank.")
        return v.strip()

    @field_validator("middle_name", "father_name", "address", mode="before")
    @classmethod
    def _optional_text(cls, v):
        return blank_to_none(v)

    @field_validator("gender")
    @classmethod
    def _gender(cls, v):
        return pf.canonical_choice(v, pf.GENDERS, "Gender")

    @field_validator("blood_group")
    @classmethod
    def _blood_group(cls, v):
        return pf.canonical_choice(v, pf.BLOOD_GROUPS, "Blood group")

    @field_validator("mobile")
    @classmethod
    def _mobile(cls, v):
        return pf.check_mobile(v)

    @field_validator("date_of_birth")
    @classmethod
    def _dob(cls, v):
        return pf.check_date_of_birth(v)


async def _college_names(db: AsyncSession) -> dict:
    return {cid: name for cid, name in (await db.execute(select(College.id, College.name))).all()}


def _student_dict(u: User, latest_semester: Optional[str] = None, college_names: Optional[dict] = None) -> dict:
    return {
        "id": str(u.id),
        "email": u.email,
        "full_name": u.full_name,
        "title": u.title,
        "first_name": u.first_name,
        "middle_name": u.middle_name,
        "last_name": u.last_name,
        "student_roll": u.student_roll,
        "mobile": u.mobile,
        "date_of_birth": u.date_of_birth.isoformat() if u.date_of_birth else None,
        "gender": u.gender,
        "blood_group": u.blood_group,
        "father_name": u.father_name,
        "address": u.address,
        "admission_year": u.admission_year,
        "program_id": str(u.program_id) if u.program_id else None,
        "program_name": u.program.name if u.program else None,
        "program_code": u.program.code if u.program else None,
        "program_level": u.program.level if u.program else None,   # UG / PG / PhD (Program.level) — lets the UI hide PG/PhD-only sections for UG
        "department_id": str(u.department_id) if u.department_id else None,
        "department_name": u.department.name if u.department else None,
        "college_id": str(u.college_id) if u.college_id else None,
        "college_name": (college_names or {}).get(u.college_id) if u.college_id else None,
        # The student's assigned AcademicCalendar (null = not assigned) — distinct from `admission_year`.
        "academic_year_id": str(u.academic_year_id) if u.academic_year_id else None,
        "academic_year": u.academic_calendar.academic_year if u.academic_calendar else None,
        "is_active": u.is_active,
        "withdrawn_at": u.withdrawn_at.isoformat() if u.withdrawn_at else None,
        "withdrawal_reason": u.withdrawal_reason,
        "session": str(u.admission_year) if u.admission_year else None,   # "Session Year" = admission year (AU.2)
        "must_change_password": u.must_change_password,
        # Derived from Course Registrations / Enrollments, never stored on the student.
        "latest_semester": latest_semester,
    }


_LOAD = (selectinload(User.program), selectinload(User.department), selectinload(User.academic_calendar))


async def _validate_college_programme(db: AsyncSession, college_id: Optional[UUID], program_id: Optional[UUID]) -> None:
    """A student's Programme must be one the student's College offers: the
    pair must exist in `ams_college_programs` (the mapping Super Admin
    configures). Skipped when either side is empty. Enforced here, in the
    backend — the Edit dialog's dependent dropdowns are only a convenience."""
    if not college_id or not program_id:
        return
    mapped = (await db.execute(
        select(CollegeProgram.id).where(CollegeProgram.college_id == college_id, CollegeProgram.program_id == program_id).limit(1)
    )).scalar_one_or_none()
    if mapped is None:
        college, program = await db.get(College, college_id), await db.get(Program, program_id)
        raise HTTPException(
            400,
            f"Programme '{program.name}' is not offered by College '{college.name}'. "
            "Map the programme to the college under Administration first, or choose a different combination.",
        )


async def _latest_semesters(db: AsyncSession, student_ids: list[UUID]) -> dict[UUID, str]:
    """student_id -> name of the most recent semester (by semester start date) in
    which the student has a Course Registration or an Enrollment. Two batched
    queries for the whole page — no per-student queries. Semester only: the
    student's Academic Year is `User.academic_year_id`, not derived from these."""
    if not student_ids:
        return {}
    reg = (
        select(CourseRegistration.student_id, Semester.name, Semester.start_date)
        .select_from(CourseRegistration)
        .join(Semester, Semester.id == CourseRegistration.semester_id)
        .where(CourseRegistration.student_id.in_(student_ids))
    )
    enr = (
        select(StudentEnrollment.student_id, Semester.name, Semester.start_date)
        .select_from(StudentEnrollment)
        .join(CourseOffering, CourseOffering.id == StudentEnrollment.offering_id)
        .join(Semester, Semester.id == CourseOffering.semester_id)
        .where(StudentEnrollment.student_id.in_(student_ids))
    )
    best: dict[UUID, tuple] = {}
    for query in (reg, enr):
        for sid, semester, start in (await db.execute(query)).all():
            if sid not in best or start > best[sid][1]:
                best[sid] = (semester, start)
    return {sid: v[0] for sid, v in best.items()}


async def _conditions(user: User, db: AsyncSession, *, q=None, academic_year_id=None, semester_id=None, department_id=None,
                      program_id=None, college_id=None, session=None, withdrawn: bool = False) -> list:
    conditions = [student_user_clause(), User.withdrawn_at.is_not(None) if withdrawn else User.withdrawn_at.is_(None),
                  *(await _scope_conditions(user, db))]
    if department_id:
        conditions.append(User.department_id == department_id)
    if program_id:
        conditions.append(User.program_id == program_id)
    if college_id:
        conditions.append(User.college_id == college_id)
    if academic_year_id:
        conditions.append(User.academic_year_id == academic_year_id)
    if session:
        conditions.append(User.admission_year == session)
    if semester_id:
        reg = select(CourseRegistration.student_id).where(CourseRegistration.semester_id == semester_id)
        enr = (
            select(StudentEnrollment.student_id)
            .join(CourseOffering, CourseOffering.id == StudentEnrollment.offering_id)
            .where(CourseOffering.semester_id == semester_id)
        )
        conditions.append(or_(User.id.in_(reg), User.id.in_(enr)))
    if q and q.strip():
        like = f"%{q.strip()}%"
        conditions.append(or_(
            func.concat_ws(" ", User.first_name, User.middle_name, User.last_name).ilike(like),
            User.email.ilike(like), User.student_roll.ilike(like),
        ))
    return conditions


_ORDER = (User.student_roll.asc().nulls_last(), User.first_name, User.id)


@router.get("")
async def list_students(
    q: Optional[str] = None,
    academic_year_id: Optional[UUID] = None,
    semester_id: Optional[UUID] = None,
    department_id: Optional[UUID] = None,
    program_id: Optional[UUID] = None,
    college_id: Optional[UUID] = None,
    session: Optional[int] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    withdrawn: bool = False,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(*_LIST_ROLES)),
):
    """Students the caller may see (AU.1 scope), every filter combined with AND, paginated. Filters are applied in
    SQL: department / programme / college / academic year (the assigned AcademicCalendar) / session (admission year)
    are the student's own columns; semester = students with a Course Registration OR an Enrollment in it. `q`
    searches name, email and roll number. ABC ID is never searched or returned here."""
    conditions = await _conditions(user, db, q=q, academic_year_id=academic_year_id, semester_id=semester_id,
                                   department_id=department_id, program_id=program_id, college_id=college_id, session=session, withdrawn=withdrawn)
    total = (await db.execute(select(func.count()).select_from(User).where(*conditions))).scalar_one()
    students = (await db.execute(
        select(User).where(*conditions).options(*_LOAD).order_by(*_ORDER).offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()
    latest = await _latest_semesters(db, [u.id for u in students])
    names = await _college_names(db)
    return {
        "items": [_for_viewer(_student_dict(u, latest.get(u.id), names), user) for u in students],
        "total": total, "page": page, "page_size": page_size,
    }


@router.get("/filter-options")
async def filter_options(db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_LIST_ROLES))):
    """The filter lists for the caller's role (AU.2): an Incharge sees only in-scope Programmes and the Colleges
    offering them; an HOD only their own Department. Sessions are the admission years present in the caller's scope."""
    programs = select(Program).order_by(Program.name)
    if user.active_role in INCHARGE_SCOPE_ROLES:
        programs = programs.where(incharge_scope_clause(incharge_scopes_held(user)))
    program_rows = (await db.execute(programs)).scalars().all()
    colleges = select(College).order_by(College.name)
    if user.active_role in INCHARGE_SCOPE_ROLES:
        colleges = colleges.where(College.id.in_(select(CollegeProgram.college_id).where(CollegeProgram.program_id.in_([p.id for p in program_rows]))))
    if user.active_role in DEAN_ROLES:
        colleges = colleges.where(College.id == getattr(user.active_role_assignment, "college_id", None))
    departments = select(Department).order_by(Department.name)
    if user.active_role == UserRole.HOD:
        departments = departments.where(Department.id == user.active_department_id)
    scope = await _scope_conditions(user, db)
    sessions = (await db.execute(select(User.admission_year).where(student_user_clause(), User.admission_year.is_not(None), *scope)
                                 .distinct().order_by(User.admission_year.desc()))).scalars().all()
    calendars = (await db.execute(select(AcademicCalendar).order_by(AcademicCalendar.academic_year.desc()))).scalars().all()
    semesters = (await db.execute(select(Semester).order_by(Semester.start_date))).scalars().all()
    return {
        "colleges": [{"id": str(c.id), "name": c.name} for c in (await db.execute(colleges)).scalars().all()],
        "academic_years": [{"id": str(c.id), "name": c.academic_year} for c in calendars],
        "sessions": [str(y) for y in sessions],
        "semesters": [{"id": str(m.id), "name": m.name, "academic_year_id": str(m.calendar_id)} for m in semesters],
        "programmes": [{"id": str(p.id), "name": p.name} for p in program_rows],
        "departments": [{"id": str(d.id), "name": d.name} for d in (await db.execute(departments)).scalars().all()],
        "department_fixed": user.active_role == UserRole.HOD,
        "can_edit": user.active_role == UserRole.SUPER_ADMIN,
    }


@router.get("/export")
async def export_students(
    q: Optional[str] = None, academic_year_id: Optional[UUID] = None, semester_id: Optional[UUID] = None,
    department_id: Optional[UUID] = None, program_id: Optional[UUID] = None, college_id: Optional[UUID] = None,
    session: Optional[int] = None, withdrawn: bool = False,
    db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_LIST_ROLES)),
):
    """The current filtered list as .xlsx (AU.5) — same scope, filters and order as the list, all pages."""
    import io
    from fastapi.responses import Response
    from openpyxl import Workbook
    from openpyxl.styles import Font
    conditions = await _conditions(user, db, q=q, academic_year_id=academic_year_id, semester_id=semester_id,
                                   department_id=department_id, program_id=program_id, college_id=college_id, session=session, withdrawn=withdrawn)
    students = (await db.execute(select(User).where(*conditions).options(*_LOAD).order_by(*_ORDER))).scalars().all()
    latest = await _latest_semesters(db, [u.id for u in students])
    names = await _college_names(db)
    wb = Workbook()
    ws = wb.active
    ws.title = "Students"
    headers = ["SL No", "College", "Department", "Programme", "Roll No", "Name", "Gender", "Session", "Academic Year", "Semester", "Email", "Status"]
    personal = user.active_role in _PERSONAL_ROLES
    if personal:
        headers += ["Mobile", "Date of Birth", "Blood Group", "Father's Name", "Address"]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for i, u in enumerate(students, 1):
        row = [i, names.get(u.college_id) if u.college_id else None, u.department.name if u.department else None,
               u.program.name if u.program else None, u.student_roll, u.full_name, u.gender, u.admission_year,
               u.academic_calendar.academic_year if u.academic_calendar else None, latest.get(u.id), u.email,
               "Active" if u.is_active else "Inactive"]
        if personal:
            row += [u.mobile, u.date_of_birth.isoformat() if u.date_of_birth else None, u.blood_group, u.father_name, u.address]
        ws.append(row)
    for col in ws.columns:
        ws.column_dimensions[col[0].column_letter].width = min(max(len(str(c.value or "")) for c in col) + 2, 50)
    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="students.xlsx"'})


async def _get_student(db: AsyncSession, student_id: UUID, viewer: Optional[User] = None) -> User:
    # populate_existing: after an edit the session still holds the student with its old
    # (already-loaded) programme / department / academic-year relationships — re-read them.
    student = (await db.execute(
        select(User).where(User.id == student_id, student_user_clause(), *(await _scope_conditions(viewer, db) if viewer else []))
        .options(*_LOAD).execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if not student:
        raise HTTPException(404, "Student not found.")
    return student


async def _render(db: AsyncSession, student_id: UUID) -> dict:
    student = await _get_student(db, student_id)
    latest = await _latest_semesters(db, [student.id])
    return _student_dict(student, latest.get(student.id), await _college_names(db))


@router.get("/{student_id}")
async def get_student(
    student_id: UUID, db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(*_LIST_ROLES)),
):
    await _get_student(db, student_id, user)   # 404 outside the caller's scope
    return _for_viewer(await _render(db, student_id), user)


@router.get("/{student_id}/overview")
async def student_overview(student_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_LIST_ROLES))):
    """View Details / View Committee (AU.3): the profile plus the Advisory Committee members and the current status of
    the student's PPW, Synopsis, Thesis and Progress Report. Read-only; same scope as the list."""
    from app.models.ppw import Ppw
    from app.models.progress_report import ProgressReport
    from app.models.research import AdvisoryCommittee, CommitteeMember
    from app.models.synopsis import Synopsis
    from app.models.thesis import Thesis
    student = await _get_student(db, student_id, user)
    latest = await _latest_semesters(db, [student.id])
    profile = _for_viewer(_student_dict(student, latest.get(student.id), await _college_names(db)), user)
    committee = (await db.execute(select(AdvisoryCommittee).options(
        selectinload(AdvisoryCommittee.members).selectinload(CommitteeMember.faculty).selectinload(User.department))
        .where(AdvisoryCommittee.student_id == student.id))).scalar_one_or_none()
    role_order = {"major_advisor": 0, "co_major_advisor": 1, "member_major": 2, "member_minor": 3, "supporting": 4, "member_others": 5}

    def newest(model):
        return select(model).where(model.student_id == student.id).order_by(model.created_at.desc()).limit(1)
    ppw = (await db.execute(select(Ppw).where(Ppw.student_id == student.id))).scalar_one_or_none()
    synopsis = (await db.execute(newest(Synopsis))).scalar_one_or_none()
    thesis = (await db.execute(newest(Thesis))).scalar_one_or_none()
    report = (await db.execute(newest(ProgressReport))).scalar_one_or_none()
    label = lambda v: v.replace("_", " ").capitalize() if v else None  # noqa: E731
    return {
        **profile,
        **await _academic_record(db, student, user),
        "can_withdraw": user.active_role in _WITHDRAW_ROLES,
        "committee": None if not committee else {
            "status": committee.status, "status_label": "Released" if student.withdrawn_at else label(committee.status), "research_title": committee.research_title,
            "members": [{"role": m.role.replace("_", " ").title(),
                         "name": m.faculty.full_name if m.faculty else m.external_name,
                         "department": m.faculty.department.name if m.faculty and m.faculty.department else m.external_institute,
                         "accepted": m.accepted}
                        for m in sorted(committee.members, key=lambda m: role_order.get(m.role, 9))],
        },
        "workflows": [
            {"module": "PPW", "status": label(ppw.status) if ppw else None},
            {"module": "Synopsis", "status": label(synopsis.status) if synopsis else None},
            {"module": f"Thesis ({thesis.thesis_type})" if thesis else "Thesis", "status": label(thesis.status) if thesis else None},
            {"module": "Progress Report", "status": label(report.status) if report else None},
        ],
    }


async def _academic_record(db: AsyncSession, student: User, viewer: User) -> dict:
    """Course registrations by semester, published results and every request's approval history."""
    from app.api.v1.endpoints.requests import _STATE_LABEL, _Ctx, _name
    from app.core import request_tracker as rt
    from app.core.result_service import gpa_text
    from app.models.course import Course
    from app.models.grading import StudentSemesterResult
    rows = (await db.execute(
        select(Semester.name, Course.course_number, Course.title, StudentEnrollment.status)
        .select_from(StudentEnrollment).join(CourseOffering, CourseOffering.id == StudentEnrollment.offering_id)
        .join(Course, Course.id == CourseOffering.course_id).join(Semester, Semester.id == CourseOffering.semester_id)
        .where(StudentEnrollment.student_id == student.id).order_by(Semester.start_date, Course.course_number))).all()
    results = (await db.execute(select(StudentSemesterResult).where(
        StudentSemesterResult.student_id == student.id, StudentSemesterResult.status == "published"))).scalars().all()
    requests = [t for t in await rt.all_requests(db) if t.student_id == student.id]
    ids = {e.actor_id for t in requests for e in t.events if e.actor_id}
    people = {u.id: u for u in (await db.execute(select(User).where(User.id.in_(ids)))).scalars().all()} if ids else {}
    ctx = _Ctx(viewer, people, set())
    return {
        "registrations": [{"semester": s, "course_number": n, "title": title, "status": status} for s, n, title, status in rows],
        "results": [{"semester": r.semester_name, "gpa": gpa_text(r), "result_status": r.result_status} for r in results],
        "history": [{
            "module": t.module_label, "title": t.title,
            "state": _STATE_LABEL["withdrawn"] if student.withdrawn_at and t.state in ("in_progress", "revised") else _STATE_LABEL.get(t.state, t.state),
            "events": [{"at": e.at.isoformat() if e.at else None, "action": e.action, "stage": e.label, "by": _name(ctx, e.actor_id), "remark": e.remark} for e in t.events],
        } for t in requests],
    }


class WithdrawalIn(BaseModel):
    reason: str = ""


async def _set_withdrawn(db: AsyncSession, student_id: UUID, actor: User, reason: str, withdraw: bool) -> dict:
    student = await _get_student(db, student_id, actor)      # 404 outside the HOD's department / Incharge's programmes
    if bool(student.withdrawn_at) == withdraw:
        raise HTTPException(409, "This student is already withdrawn." if withdraw else "This student is not withdrawn.")
    old_reason = student.withdrawal_reason
    student.withdrawn_at = datetime.now(timezone.utc) if withdraw else None
    student.withdrawn_by = actor.id if withdraw else None
    student.withdrawal_reason = reason if withdraw else None
    db.add(AuditLog(user_id=actor.id, action="student.withdrawn" if withdraw else "student.restored", entity_type="user", entity_id=str(student.id),
                    role_context=actor.active_role.value, new_value={"reason": reason or None, "withdrawal_reason": old_reason}))
    await db.commit()
    return {"message": "Student marked as withdrawn." if withdraw else "Student restored."}


@router.post("/{student_id}/withdraw")
async def withdraw_student(student_id: UUID, body: WithdrawalIn, db: AsyncSession = Depends(get_db), actor: User = Depends(require_roles(*_WITHDRAW_ROLES))):
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(400, "Enter the reason for withdrawal.")
    return await _set_withdrawn(db, student_id, actor, reason, True)


@router.post("/{student_id}/restore")
async def restore_student(student_id: UUID, body: WithdrawalIn, db: AsyncSession = Depends(get_db), actor: User = Depends(require_roles(*_WITHDRAW_ROLES))):
    return await _set_withdrawn(db, student_id, actor, body.reason.strip(), False)


@router.patch("/{student_id}")
async def update_student(
    student_id: UUID, body: StudentUpdate, db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_roles(*_MANAGE_ROLES)),
):
    """Edit any student profile field. Foreign keys are verified to exist, the
    resulting Programme/Department pair must satisfy the existing Programme<->
    Department association (the same rule Users already obey), an `academic_year_id`
    must be an existing AcademicCalendar (any status; null clears it), and the
    resulting College + Programme must be a mapped pair (`ams_college_programs`).
    The two pair rules judge the COMPLETE RESULTING STATE (fields in the request replace
    the stored ones; the rest are read from the student), and every check runs
    before any field is written, so a rejected request changes nothing. They
    are evaluated only when the request touches a relationship field (college,
    programme, department), so an unrelated edit (e.g. a phone number) is never
    blocked by a legacy combination that predates the rule. College is
    independent of Department (section T.5): no College/Department rule
    exists. Changing programme/department affects only what the student can
    select from now on — existing registrations and enrollments are history
    and are not rewritten."""
    student = await _get_student(db, student_id)
    updates = body.model_dump(exclude_unset=True)
    roll_reason = (updates.pop("student_roll_reason", None) or "").strip()

    if updates.get("is_active") is False:
        # Deactivation can take Super Admin authority away from an account that ALSO holds SUPER_ADMIN (reachable only for
        # an account with a STUDENT assignment layered onto Super Admin, e.g. through update_user's additive role field).
        # It therefore joins the shared Super Admin protocol (app/core/super_admin_guard.py): shared advisory lock, then the
        # actor + target row locks in ascending id order, then the actor re-check, THEN the last-Super-Admin check. Ordinary
        # student deactivation is unchanged apart from taking those locks.
        await lock_actor_and_target(db, actor.id, student.id)
        if await is_active_super_admin(db, student.id) and await count_other_active_super_admins(db, student.id) < 1:
            raise HTTPException(400, "Cannot deactivate: at least one active Super Admin must remain.")

    if updates.get("program_id") and not await db.get(Program, updates["program_id"]):
        raise HTTPException(400, "The specified programme does not exist.")
    final_program = await db.get(Program, updates.get("program_id", student.program_id)) if updates.get("program_id", student.program_id) else None
    is_ug = bool(final_program and final_program.level == "UG")
    if "department_id" in updates and updates["department_id"] is None and not is_ug:
        raise HTTPException(422, "Department cannot be cleared for a PG/PhD student.")      # PG/PhD: unchanged rule
    if is_ug and ("college_id" in updates and updates["college_id"] is None):
        raise HTTPException(422, "A UG student must belong to a college.")
    if updates.get("department_id") and not await db.get(Department, updates["department_id"]):
        raise HTTPException(400, "The specified department does not exist.")
    if updates.get("college_id") and not await db.get(College, updates["college_id"]):
        raise HTTPException(400, "The specified college does not exist.")
    if updates.get("academic_year_id") and not await db.get(AcademicCalendar, updates["academic_year_id"]):
        raise HTTPException(400, "The specified academic year does not exist.")
    if "program_id" in updates or "department_id" in updates:
        await validate_program_department_pair(
            updates.get("program_id", student.program_id), updates.get("department_id", student.department_id), db,
        )
    if "program_id" in updates or "college_id" in updates:
        # Final college: the request's value (null clears it, so there is nothing
        # to check against), else the stored one.
        final_college_id = updates["college_id"] if "college_id" in updates else student.college_id
        await _validate_college_programme(db, final_college_id, updates.get("program_id", student.program_id))

    if "email" in updates:
        updates["email"] = updates["email"].lower()
        if updates["email"] != student.email:
            taken = await db.execute(select(User.id).where(User.email == updates["email"], User.id != student.id))
            if taken.scalar_one_or_none():
                raise HTTPException(409, "Email already registered.")
    old_roll = student.student_roll
    if "student_roll" in updates and updates["student_roll"] != old_roll:
        # Explicit Super Admin correction of a roll number (incl. legacy ones): it must be a
        # canonical YEAR-CODE-NNN value and carry a reason; nothing is converted automatically.
        fmt_error = canonical_roll_error(updates["student_roll"])
        if fmt_error:
            raise HTTPException(422, fmt_error)
        if len(roll_reason) < 5:
            raise HTTPException(422, "A reason (at least 5 characters) is required when changing a roll number.")
        taken = await db.execute(select(User.id).where(User.student_roll == updates["student_roll"], User.id != student.id))
        if taken.scalar_one_or_none():
            raise HTTPException(409, "Roll number already in use.")
        # Configurable roll numbers: `…-7` and `…-007` are the same number.
        if await find_numeric_equivalent(db, updates["student_roll"], exclude_user_id=student.id):
            raise HTTPException(409, "Roll number already in use (an existing roll number has the same year, code and sequence number).")

    roll_changed = "student_roll" in updates and updates["student_roll"] != old_roll
    for field, value in updates.items():
        setattr(student, field, value)
    # The application-level checks above cannot see a concurrent, not-yet-committed request. The
    # database is the final arbiter: the unique indexes on ams_users.student_roll (exact) and
    # uq_ams_users_student_roll_equivalent (`…-7` == `…-007`) reject the loser. Every statement that
    # can flush the UPDATE (the candidate lookup, the counter upsert) therefore sits inside this
    # try, so a lost race is a clean 409 — never a 500 — and nothing is half-applied.
    try:
        # Orientation keeps a unique COPY of the roll number issued at selection;
        # keep it consistent with the canonical User.student_roll.
        if roll_changed:
            candidate = (await db.execute(
                select(OrientationCandidate).where(OrientationCandidate.student_user_id == student.id)
            )).scalar_one_or_none()
            if candidate:
                candidate.roll_no = updates["student_roll"]
            # Manual roll change: audit trail (old/new/actor/time) and keep the
            # generator's counter at or above a manually assigned new-format number.
            db.add(AuditLog(
                user_id=actor.id, action="student_roll_manual_change", entity_type="student", entity_id=str(student.id),
                old_value={"student_roll": old_roll}, new_value={"student_roll": updates["student_roll"]},
                metadata_={"source": "PATCH /students/{id}", "reason": roll_reason, "candidate_roll_synced": candidate is not None},
            ))
            await register_manual_roll(db, updates["student_roll"])
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "Could not update student: the email or roll number conflicts with an existing record "
                                 "(a roll number with the same year, code and sequence number may have just been assigned).")

    return await _render(db, student_id)
