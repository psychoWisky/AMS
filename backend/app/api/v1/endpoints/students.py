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
from datetime import date
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import select, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.endpoints.departments import validate_program_department_pair
from app.core.super_admin_guard import count_other_active_super_admins, is_active_super_admin, lock_actor_and_target
from app.core import profile_fields as pf
from app.core.dependencies import require_roles, student_user_clause
from app.db.base import get_db
from app.models.academic import AcademicCalendar, Semester
from app.models.course import CourseOffering
from app.models.enrollment import CourseRegistration, StudentEnrollment
from app.models.orientation import OrientationCandidate
from app.models.audit import AuditLog
from app.core.roll_number import canonical_roll_error, find_numeric_equivalent, register_manual_roll
from app.models.user import College, CollegeProgram, Department, Program, User, UserRole
from app.core.profile_fields import blank_to_none, is_blank

router = APIRouter(prefix="/students", tags=["Students (Super Admin)"])

_MANAGE_ROLES = (UserRole.SUPER_ADMIN,)
# VC read-only dashboard (External Examiner Selection task) — a SEPARATE tuple, used ONLY on the two
# GET routes below. Deliberately NOT added to _MANAGE_ROLES itself, which also gates PATCH — VC must
# never gain student-editing rights merely by being able to view the list.
_READ_ROLES = (*_MANAGE_ROLES, UserRole.VICE_CHANCELLOR)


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

    @field_validator("email", "program_id", "department_id", "is_active", mode="before")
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
        "department_id": str(u.department_id) if u.department_id else None,
        "department_name": u.department.name if u.department else None,
        "college_id": str(u.college_id) if u.college_id else None,
        "college_name": (college_names or {}).get(u.college_id) if u.college_id else None,
        # The student's assigned AcademicCalendar (null = not assigned) — distinct from `admission_year`.
        "academic_year_id": str(u.academic_year_id) if u.academic_year_id else None,
        "academic_year": u.academic_calendar.academic_year if u.academic_calendar else None,
        "is_active": u.is_active,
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


@router.get("")
async def list_students(
    q: Optional[str] = None,
    academic_year_id: Optional[UUID] = None,
    semester_id: Optional[UUID] = None,
    department_id: Optional[UUID] = None,
    program_id: Optional[UUID] = None,
    college_id: Optional[UUID] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_roles(*_READ_ROLES)),
):
    """All students, newest filters combined with AND, paginated. Filters are
    applied in SQL:
      department_id / program_id / college_id / academic_year_id — the student's
        own columns (`academic_year_id` = the assigned AcademicCalendar).
      semester_id — students who have a Course Registration OR an Enrollment in
        that semester (independent of the assigned Academic Year). `IN
        (subquery)` is used, so a student with many matching records still
        appears once.
    `q` searches name, email and roll number. ABC ID is never searched or
    returned here — it is a student-only, student-viewable-only identifier
    (see auth.py's `update_my_profile`/`_user_dict`); not even Super Admin
    sees it through this endpoint."""
    conditions = [student_user_clause()]
    if department_id:
        conditions.append(User.department_id == department_id)
    if program_id:
        conditions.append(User.program_id == program_id)
    if college_id:
        conditions.append(User.college_id == college_id)
    if academic_year_id:
        conditions.append(User.academic_year_id == academic_year_id)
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

    total = (await db.execute(select(func.count()).select_from(User).where(*conditions))).scalar_one()
    students = (await db.execute(
        select(User).where(*conditions).options(*_LOAD)
        .order_by(User.student_roll.asc().nulls_last(), User.first_name, User.id)
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()
    latest = await _latest_semesters(db, [u.id for u in students])
    names = await _college_names(db)
    return {
        "items": [_student_dict(u, latest.get(u.id), names) for u in students],
        "total": total, "page": page, "page_size": page_size,
    }


async def _get_student(db: AsyncSession, student_id: UUID) -> User:
    # populate_existing: after an edit the session still holds the student with its old
    # (already-loaded) programme / department / academic-year relationships — re-read them.
    student = (await db.execute(
        select(User).where(User.id == student_id, student_user_clause()).options(*_LOAD).execution_options(populate_existing=True)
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
    _: User = Depends(require_roles(*_READ_ROLES)),
):
    return await _render(db, student_id)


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
