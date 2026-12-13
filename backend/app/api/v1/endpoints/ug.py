"""UG (undergraduate) professional-year workflow: professional-year assignment, automatic enrolment, CoE theory-marks entry, and professional-year result
compilation / publication. The UG gradesheet itself is created, filled and approved through the existing /grading endpoints (scheme `ug`); this module holds what is
UG-only. Authorization is derived from the caller's ACTIVE role and the persisted records (a UG Incharge Academic Cell sees only the programmes of its scope); nothing the
client sends is trusted as authority, and a record out of scope is reported as 404."""
from datetime import datetime, timezone
from decimal import Decimal
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.endpoints import grading as g
from app.api.v1.endpoints.courses import _authorize_department_manage
from app.core import gradesheet_flow as flow
from app.core import ug, ug_calc, ug_rules
from app.core.dependencies import get_current_user, require_roles, student_user_clause
from app.core.student_scope import INCHARGE_SCOPE_ROLES, incharge_can_access_program, incharge_scope_clause, incharge_scopes_held
from app.core.ug_visibility import student_view_policy
from app.db.base import get_db
from app.models.academic import AcademicCalendar
from app.models.course import Course, CourseOffering
from app.models.enrollment import StudentEnrollment
from app.models.grading import GradeEntry, GradeEntryMark, GradeSheet
from app.core.config import settings
from app.models.ug import YEAR_LABELS, UgBatchReview, UgModerationCommittee, UgRepeatOverride, UgYearAssignment, UgYearResult, UgYearResultCourse, UgYearResultVersion
from app.models.user import College, CollegeProgram, Department, Program, User, UserRole

router = APIRouter(prefix="/ug", tags=["UG"])

_COE = UserRole.CONTROLLER_OF_EXAMINATION
_ASSIGN_ROLES = (UserRole.SUPER_ADMIN, *INCHARGE_SCOPE_ROLES)
_STAFF_RESULT_ROLES = (UserRole.SUPER_ADMIN, _COE, *INCHARGE_SCOPE_ROLES)


def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt else None


async def _ug_student(db: AsyncSession, student_id: UUID) -> tuple[User, Program]:
    student = (await db.execute(select(User).where(User.id == student_id, student_user_clause()))).scalar_one_or_none()
    program = await db.get(Program, student.program_id) if student and student.program_id else None
    if not student or not program or program.level != "UG":
        raise HTTPException(404, "UG student not found.")
    return student, program


def _in_scope(user: User, program: Optional[Program]) -> bool:
    """SUPER_ADMIN / CoE: every UG programme. An Incharge Academic Cell: only the programmes of its (UG, faculty) scopes."""
    if user.active_role in (UserRole.SUPER_ADMIN, _COE):
        return True
    return user.active_role in INCHARGE_SCOPE_ROLES and incharge_can_access_program(incharge_scopes_held(user), program)


async def _owed(db: AsyncSession, state: dict) -> list:
    """What the student still owes, with course numbers (for the UI and the audit)."""
    ids = [o["course_id"] for o in state["obligations"] if o["course_id"]]
    nums = {c.id: c.course_number for c in (await db.execute(select(Course).where(Course.id.in_(ids)))).scalars().all()} if ids else {}
    return [{"kind": o["kind"], "label": ug_rules.OBLIGATION_LABELS[o["kind"]], "course_number": nums.get(o["course_id"]), "reason": o["reason"]} for o in state["obligations"]]


async def _owed_text(db: AsyncSession, state: dict) -> str:
    return "; ".join(f"{o['label']}{' - ' + o['course_number'] if o['course_number'] else ''}" for o in await _owed(db, state))


# ── Student side ─────────────────────────────────────────────────────────────

@router.get("/me")
async def my_ug_status(db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.STUDENT))):
    """Whether the caller is a UG student, their professional year and their automatically allocated courses (no selection, no registration card)."""
    level = await ug.student_level(db, user.id)
    if level != "UG":
        return {"is_ug": False}
    year = await ug.current_year(db, user.id)
    rows = (await db.execute(
        select(CourseOffering).options(selectinload(CourseOffering.course), selectinload(CourseOffering.calendar), selectinload(CourseOffering.faculty_assignments))
        .join(StudentEnrollment, StudentEnrollment.offering_id == CourseOffering.id)
        .where(StudentEnrollment.student_id == user.id, StudentEnrollment.status == "approved", CourseOffering.professional_year.is_not(None))
        .order_by(CourseOffering.professional_year, CourseOffering.created_at))).scalars().all()
    return {"is_ug": True, "professional_year": year, "professional_year_label": YEAR_LABELS.get(year) if year else None,
            "courses": [{"offering_id": str(o.id), "course_number": o.course.course_number, "course_title": o.course.title, "credit_structure": o.course.credit_structure,
                         "academic_year": o.calendar.academic_year if o.calendar else None, "professional_year": o.professional_year,
                         "professional_year_label": YEAR_LABELS.get(o.professional_year)} for o in rows]}


# ── Programmes and professional-year assignment ──────────────────────────────

@router.get("/programmes")
async def ug_programmes(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Active UG programmes (the targets of a UG offering / assignment). An Incharge Academic Cell sees only its own scope."""
    if user.active_role not in (UserRole.SUPER_ADMIN, UserRole.HOD, _COE, *INCHARGE_SCOPE_ROLES):
        raise HTTPException(403, "Insufficient permissions.")
    q = select(Program).where(Program.level == "UG", Program.is_active == True).order_by(Program.name)   # noqa: E712
    if user.active_role in INCHARGE_SCOPE_ROLES:
        q = q.where(incharge_scope_clause(incharge_scopes_held(user)))
    return [{"id": str(p.id), "name": p.name, "code": p.code, "faculty": p.faculty, "duration_years": p.duration_years} for p in (await db.execute(q)).scalars().all()]


@router.get("/programmes/{program_id}/colleges")
async def ug_programme_colleges(program_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """The colleges that offer a UG programme (a moderation batch is one college's students)."""
    if user.active_role not in (UserRole.SUPER_ADMIN, _COE, *INCHARGE_SCOPE_ROLES):
        raise HTTPException(403, "Insufficient permissions.")
    rows = (await db.execute(select(College).join(CollegeProgram, CollegeProgram.college_id == College.id).where(CollegeProgram.program_id == program_id).order_by(College.name))).scalars().all()
    return [{"id": str(c.id), "name": c.name} for c in rows]


@router.get("/students")
async def ug_students(program_id: Optional[UUID] = None, professional_year: Optional[int] = None, unassigned: bool = False, q: Optional[str] = None,
                      college_id: Optional[UUID] = None, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_ASSIGN_ROLES))):
    """UG students: they belong to a COLLEGE (and a programme), not to a department."""
    stmt = (select(User, UgYearAssignment.professional_year, Program.name, College.name).join(Program, Program.id == User.program_id)
            .outerjoin(UgYearAssignment, UgYearAssignment.student_id == User.id).outerjoin(College, College.id == User.college_id)
            .where(Program.level == "UG", student_user_clause()).order_by(User.student_roll, User.first_name).limit(500))
    if college_id:
        stmt = stmt.where(User.college_id == college_id)
    if user.active_role in INCHARGE_SCOPE_ROLES:
        stmt = stmt.where(incharge_scope_clause(incharge_scopes_held(user)))
    if program_id:
        stmt = stmt.where(User.program_id == program_id)
    if professional_year:
        stmt = stmt.where(UgYearAssignment.professional_year == professional_year)
    if unassigned:
        stmt = stmt.where(UgYearAssignment.professional_year.is_(None))
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(User.student_roll.ilike(like), User.first_name.ilike(like), User.last_name.ilike(like), User.email.ilike(like)))
    return [{"id": str(u.id), "name": u.full_name, "roll": u.student_roll, "email": u.email, "program_id": str(u.program_id), "program": pname, "is_active": u.is_active,
             "college_id": str(u.college_id) if u.college_id else None, "college": cname,
             "professional_year": y, "professional_year_label": YEAR_LABELS.get(y) if y else None} for u, y, pname, cname in (await db.execute(stmt)).all()]


@router.get("/students/missing-college")
async def ug_students_missing_college(db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_ASSIGN_ROLES))):
    """READ-ONLY data-quality report for the college-based UG structure: UG students with NO college (college is the authoritative UG association). Nothing is written or
    back-filled. `suggested_college` is offered only when the student's programme is mapped (Super Admin, College <-> Programme) to exactly ONE college; otherwise the
    college must be chosen by hand. The historical `department` is shown for reference only - it is never used to decide UG access."""
    stmt = (select(User, Program).join(Program, Program.id == User.program_id)
            .where(Program.level == "UG", student_user_clause(), User.college_id.is_(None)).order_by(Program.name, User.student_roll, User.first_name))
    if user.active_role in INCHARGE_SCOPE_ROLES:
        stmt = stmt.where(incharge_scope_clause(incharge_scopes_held(user)))
    rows = (await db.execute(stmt)).all()
    maps: dict = {}
    for pid, cid, cname in (await db.execute(select(CollegeProgram.program_id, College.id, College.name).join(College, College.id == CollegeProgram.college_id)
                                             .where(CollegeProgram.program_id.in_({p.id for _, p in rows})))).all() if rows else []:
        maps.setdefault(pid, []).append((cid, cname))
    depts = {d.id: d.name for d in (await db.execute(select(Department).where(Department.id.in_({u.department_id for u, _ in rows if u.department_id})))).scalars().all()} if rows else {}
    out = []
    for u, p in rows:
        only = maps.get(p.id, [])
        out.append({"student_id": str(u.id), "name": u.full_name, "roll": u.student_roll, "email": u.email, "is_active": u.is_active, "program_id": str(p.id), "program": p.name,
                    "historical_department": depts.get(u.department_id), "suggested_college_id": str(only[0][0]) if len(only) == 1 else None,
                    "suggested_college": only[0][1] if len(only) == 1 else None, "programme_colleges": len(only)})
    return {"count": len(out), "students": out}


@router.get("/department/students")
async def department_ug_students(offering_id: Optional[UUID] = None, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.HOD, UserRole.SUPER_ADMIN))):
    """The UG students enrolled in the UG offerings OWNED by the HOD's department (a separate UG section: UG students belong to a college, not to the department).
    Super Admin sees every department's."""
    if user.active_role == UserRole.HOD and not user.active_department_id:
        raise HTTPException(403, "Insufficient permissions.")
    stmt = (select(User, CourseOffering, Course, Program.name, College.name, UgYearAssignment.professional_year)
            .join(StudentEnrollment, StudentEnrollment.student_id == User.id).join(CourseOffering, CourseOffering.id == StudentEnrollment.offering_id)
            .join(Course, Course.id == CourseOffering.course_id).join(Program, Program.id == User.program_id)
            .outerjoin(College, College.id == User.college_id).outerjoin(UgYearAssignment, UgYearAssignment.student_id == User.id)
            .where(StudentEnrollment.status == "approved", CourseOffering.professional_year.is_not(None), Program.level == "UG", student_user_clause())
            .order_by(Course.course_number, User.student_roll, User.first_name))
    if user.active_role == UserRole.HOD:
        stmt = stmt.where(CourseOffering.department_id == user.active_department_id)
    if offering_id:
        stmt = stmt.where(CourseOffering.id == offering_id)
    return [{"student_id": str(u.id), "name": u.full_name, "roll": u.student_roll, "program": pn, "college": cn, "current_professional_year": y,
             "offering_id": str(o.id), "course_number": c.course_number, "course_title": c.title, "offering_professional_year": o.professional_year,
             "professional_year_label": YEAR_LABELS.get(o.professional_year)} for u, o, c, pn, cn, y in (await db.execute(stmt)).all()]


class YearIn(BaseModel):
    professional_year: int
    remark: Optional[str] = None

    @field_validator("professional_year")
    @classmethod
    def _valid(cls, v: int) -> int:
        if v not in (1, 2, 3, 4):
            raise ValueError("Professional year must be 1, 2, 3 or 4.")
        return v


class BulkYearIn(YearIn):
    student_ids: List[UUID]

    @field_validator("student_ids")
    @classmethod
    def _non_empty(cls, v):
        if not v:
            raise ValueError("Select at least one student.")
        return v


async def _assign(db: AsyncSession, actor: User, student_id: UUID, year: int, remark: Optional[str]) -> dict:
    student, program = await _ug_student(db, student_id)
    if not _in_scope(actor, program):
        raise HTTPException(404, "UG student not found.")
    row = (await db.execute(select(UgYearAssignment).where(UgYearAssignment.student_id == student_id).with_for_update())).scalar_one_or_none()
    old = row.professional_year if row else None
    if old is not None and year > old:      # progression: refused while anything of the current professional year is still owed (P course, supplementary, make-up, year repeat)
        state = await ug.student_state(db, student_id, old)
        if not state["progression_allowed"]:
            raise HTTPException(409, f"The student cannot progress to {YEAR_LABELS[year]}: {YEAR_LABELS[old]} is not cleared ({await _owed_text(db, state)}).")
    elif old is not None:                   # (re-)placement in the same or an earlier year = a whole-year repeat when the verdict is repeat_year: the limits apply
        blocked = await ug.repeat_blocked_many(db, [student_id], year)
        if blocked:
            raise HTTPException(409, f"The student cannot repeat {YEAR_LABELS[year]}: {blocked[student_id]}. A Super Admin override (with a reason) is required.")
    if row is None:
        db.add(UgYearAssignment(student_id=student_id, professional_year=year, remark=(remark or "").strip() or None, updated_by=actor.id))
    else:
        row.professional_year, row.remark, row.updated_by = year, (remark or "").strip() or None, actor.id
    await db.flush()
    enrolled = await ug.sync_student(db, student_id, actor.id)      # published UG offerings of this programme and year in an ACTIVE academic year (idempotent; nothing is ever removed)
    ug.audit(db, actor, "ug.year.assign", "user", student_id, {"professional_year": year, "remark": remark, "enrolled_now": enrolled}, {"professional_year": old})
    return {"student_id": str(student_id), "professional_year": year, "previous": old, "enrolled_now": enrolled}


@router.put("/students/{student_id}/professional-year")
async def set_professional_year(student_id: UUID, body: YearIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_ASSIGN_ROLES))):
    out = await _assign(db, user, student_id, body.professional_year, body.remark)
    await db.commit()
    return out


@router.post("/students/professional-year")
async def set_professional_year_bulk(body: BulkYearIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_ASSIGN_ROLES))):
    done, errors = [], []
    for sid in dict.fromkeys(body.student_ids):
        try:
            done.append(await _assign(db, user, sid, body.professional_year, body.remark))
            await db.commit()
        except HTTPException as exc:
            await db.rollback()
            errors.append({"student_id": str(sid), "detail": exc.detail})
    return {"assigned": done, "errors": errors}


# ── Offerings: automatic enrolment ───────────────────────────────────────────

@router.post("/offerings/{offering_id}/sync-enrollments")
async def sync_enrollments(offering_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.HOD, UserRole.SUPER_ADMIN))):
    """Re-run the automatic enrolment of a published UG offering (late joiners). Idempotent; never removes an enrolment."""
    o = await db.get(CourseOffering, offering_id)
    if not o or o.professional_year is None:
        raise HTTPException(404, "UG offering not found.")
    _authorize_department_manage(o.department_id, user)
    if o.status != "published":
        raise HTTPException(409, "Only a published offering enrols students.")
    res = await ug.sync_offering(db, o, user.id)
    ug.audit(db, user, "ug.offering.sync_enrol", "course_offering", o.id, res)
    await db.commit()
    return res


# ── CoE: external theory marks ───────────────────────────────────────────────

class TheoryEntry(BaseModel):
    student_id: UUID
    th1: Optional[Decimal] = None
    th2: Optional[Decimal] = None


class TheoryIn(BaseModel):
    entries: List[TheoryEntry]


@router.put("/gradesheets/{sheet_id}/theory-marks")
async def save_theory_marks(sheet_id: UUID, body: TheoryIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    """The Controller of Examination enters Theory Paper 1 and 2 (each out of 100) once the internal / practical gradesheet has been approved by the HOD and the Incharge
    Academic Cell and forwarded to the CoE. Every value is validated before anything is written."""
    sheet = await g._load_sheet(db, sheet_id)
    if not sheet or sheet.scheme != "ug":
        raise HTTPException(404, "Gradesheet not found.")
    await g._authorize_view(db, sheet, user)
    cycle = await flow.lock_open_cycle(db, sheet.id)
    stage = g._actor_stage(cycle, user, sheet) if cycle else None
    if stage is None or stage.stage_type != "coe":
        raise HTTPException(409, "The theory marks can be entered only while the gradesheet is awaiting the Controller of Examination.")
    comps = {c.code: c for c in sheet.components}
    entries = {e.student_id: e for e in sheet.entries}
    for item in body.entries:
        if item.student_id not in entries:
            raise HTTPException(400, "A submitted student is not part of this gradesheet.")
        for code in ug_calc.THEORY_CODES:
            v = getattr(item, code)
            if code in item.model_fields_set and code in ug.carried_codes(sheet, entries[item.student_id]):
                raise HTTPException(400, f"{comps[code].name}: this mark is retained from the earlier approved attempt - only the failed or missed components are repeated.")
            if v is not None and not ug_calc.in_range(g.round2(v), comps[code].max_marks):
                raise HTTPException(400, f"{comps[code].name}: marks must be between 0 and {comps[code].max_marks}.")
    for item in body.entries:
        entry = entries[item.student_id]
        by_comp = {m.component_id: m for m in entry.marks}
        for code in ug_calc.THEORY_CODES:
            if code not in item.model_fields_set:
                continue
            v = getattr(item, code)
            row = by_comp.get(comps[code].id)
            if row is None:
                row = GradeEntryMark(entry_id=entry.id, component_id=comps[code].id)
                entry.marks.append(row)
            row.marks = g.round2(v) if v is not None else None
        entry.updated_by = user.id
        await ug.upsert_outcome(db, sheet, entry, user.id)
    ug.audit(db, user, "ug.theory.marks_saved", "grade_sheet", sheet.id,
             {"entries": [{"student_id": str(i.student_id), **{c: (None if getattr(i, c) is None else str(getattr(i, c))) for c in ug_calc.THEORY_CODES if c in i.model_fields_set}} for i in body.entries]})
    await db.commit()
    return {"message": "Theory marks saved."}


# ── Professional-year results ────────────────────────────────────────────────

class CompileIn(BaseModel):
    calendar_id: UUID
    program_id: UUID
    professional_year: int
    student_ids: List[UUID]

    @field_validator("professional_year")
    @classmethod
    def _valid(cls, v: int) -> int:
        if v not in (1, 2, 3, 4):
            raise ValueError("Professional year must be 1, 2, 3 or 4.")
        return v

    @field_validator("student_ids")
    @classmethod
    def _non_empty(cls, v):
        if not v:
            raise ValueError("Select at least one student.")
        return v


class PublishIn(BaseModel):
    result_ids: List[UUID]

    @field_validator("result_ids")
    @classmethod
    def _non_empty(cls, v):
        if not v:
            raise ValueError("Select at least one result.")
        return v


def _group_offerings(calendar_id: UUID, program_id: UUID, year: int):
    return and_(CourseOffering.calendar_id == calendar_id, CourseOffering.ug_program_id == program_id, CourseOffering.professional_year == year)


# ── CoE: conversion of the raw marks to the prescribed maxima ───────────────

class ConvertIn(BaseModel):
    code: str
    raw: Decimal
    raw_max: Decimal


@router.post("/convert")
async def convert_marks(body: ConvertIn, user: User = Depends(require_roles(_COE))):
    """The Controller of Examination's conversion facility: a raw mark out of its raw maximum -> the PRESCRIBED converted maximum of that component (it1-3: /10, pr1/pr2: /20,
    th1/th2: /20), to 3 decimals (40 / 60 practical = 13.333 / 20). It only previews the formula the calculation already uses; it never changes a mark or a rule."""
    try:
        converted = ug_calc.convert(body.raw, body.raw_max, body.code)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"code": body.code, "raw": str(body.raw), "raw_max": str(body.raw_max), "converted_max": str(ug_calc.CONVERTED_MAX[body.code]), "converted": str(converted)}


@router.get("/gradesheets/{sheet_id}/conversion")
async def sheet_conversion(sheet_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    """Every entered raw mark of a UG gradesheet beside its converted value (3 dp) and the prescribed converted maximum, per student."""
    sheet = await g._load_sheet(db, sheet_id)
    if not sheet or sheet.scheme != "ug":
        raise HTTPException(404, "Gradesheet not found.")
    await g._authorize_view(db, sheet, user)
    comps = {c.code: c for c in sheet.components}
    out = []
    for e in sorted(sheet.entries, key=lambda x: (x.student.student_roll or "", x.student.full_name)):
        marks, row = ug.entry_marks(sheet, e), {}
        for code, raw in marks.items():
            row[code] = None if raw is None else {"raw": str(raw), "raw_max": str(comps[code].max_marks), "converted": str(ug_calc.convert(raw, comps[code].max_marks, code)), "converted_max": str(ug_calc.CONVERTED_MAX[code])}
        out.append({"student_id": str(e.student_id), "student_name": e.student.full_name, "student_roll": e.student.student_roll, "components": row})
    return {"sheet_id": str(sheet.id), "entries": out}


# ── Student progress: what is owed, and the history ─────────────────────────

async def _progress(db: AsyncSession, student_id: UUID) -> dict:
    year = await ug.current_year(db, student_id)
    if year is None:
        return {"professional_year": None, "outcome": "none", "progression_allowed": True, "owed": [], "history": []}
    attempts = (await ug.load_attempts(db, [student_id], year)).get(student_id, [])
    state = ug_rules.evaluate_year(year, attempts)
    cal = {c.id: c.academic_year for c in (await db.execute(select(AcademicCalendar).where(AcademicCalendar.id.in_({a["calendar_id"] for a in attempts})))).scalars().all()} if attempts else {}
    courses = {c.id: c for c in (await db.execute(select(Course).where(Course.id.in_({a["course_id"] for a in attempts})))).scalars().all()} if attempts else {}
    history = [{"course_number": courses[a["course_id"]].course_number, "academic_year": cal.get(a["calendar_id"]), "gradesheet_type": a["sheet_type"], "status": a["status"],
                "percent": ug_calc.display2(a["outcome"].percent), "grade_point": None if a["outcome"].grade_point is None else str(a["outcome"].grade_point),
                "current": state["chain"].get(a["course_id"]) is a} for a in sorted(attempts, key=lambda a: (a["cal"], a["finalized"]))]
    rs = (await ug.repeat_status(db, [student_id]))[student_id]
    ncc = []
    for y, st in rs["states"].items():
        for o in await _owed(db, {"obligations": [ob for ob in st["obligations"] if ob["kind"] == "ncc_outstanding"]}):
            ncc.append({"professional_year": y, "course_number": o["course_number"]})
    return {"professional_year": year, "professional_year_label": YEAR_LABELS[year], "outcome": state["outcome"], "progression_allowed": state["progression_allowed"],
            "f_count": state["f_count"], "f_limit": state["f_limit"], "owed": await _owed(db, state), "history": history, "ncc_outstanding": ncc,
            "repeats": _repeat_dict(rs)}


def _repeat_dict(rs: dict) -> dict:
    return {"per_year": {str(k): v for k, v in rs["usage"]["per_year"].items()}, "total": rs["usage"]["total"], "year_limit": settings.UG_YEAR_REPEAT_LIMIT,
            "lifecycle_limit": settings.UG_LIFECYCLE_REPEAT_LIMIT, "enforced": settings.UG_REPEAT_LIMITS_ENFORCED,
            "blocked": {str(k): v for k, v in rs["blocked"].items()},
            "overrides": [{"id": str(o.id), "scope": o.scope, "professional_year": o.professional_year, "additional_repeats": o.additional_repeats, "reason": o.reason,
                           "authorised_by": str(o.authorised_by), "authorised_at": _iso(o.authorised_at), "revoked_at": _iso(o.revoked_at), "revoke_reason": o.revoke_reason}
                          for o in rs["allowance"]["rows"]]}


@router.get("/students/{student_id}/progress")
async def student_progress(student_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_STAFF_RESULT_ROLES))):
    """Staff: the student's CURRENT professional-year state from the finalised gradesheets - what is still owed and every attempt (original, supplementary, make-up, repeat)."""
    _, program = await _ug_student(db, student_id)
    if not _in_scope(user, program):
        raise HTTPException(404, "UG student not found.")
    return await _progress(db, student_id)


# ── Professional-year results ────────────────────────────────────────────────

async def _published_gpas(db: AsyncSession, student_id: UUID) -> list:
    """(professional_year, gpa) of the student's PUBLISHED year results that have a GPA, one per year (the latest), by year."""
    rows = (await db.execute(select(UgYearResult.professional_year, UgYearResult.gpa, UgYearResult.published_at).where(
        UgYearResult.student_id == student_id, UgYearResult.status == "published", UgYearResult.gpa.is_not(None)).order_by(UgYearResult.professional_year, UgYearResult.published_at))).all()
    return sorted({y: g_ for y, g_, _ in rows}.items())


def _gpa_text(v) -> Optional[str]:
    return None if v is None else ug_rules.show3(Decimal(str(v)))


@router.get("/results/coe/groups")
async def coe_groups(db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    """Every (academic year, UG programme, professional year) that has UG offerings."""
    rows = (await db.execute(
        select(CourseOffering.calendar_id, AcademicCalendar.academic_year, CourseOffering.ug_program_id, Program.name, CourseOffering.professional_year, func.count())
        .join(AcademicCalendar, AcademicCalendar.id == CourseOffering.calendar_id).join(Program, Program.id == CourseOffering.ug_program_id)
        .where(CourseOffering.professional_year.is_not(None))
        .group_by(CourseOffering.calendar_id, AcademicCalendar.academic_year, CourseOffering.ug_program_id, Program.name, CourseOffering.professional_year)
        .order_by(AcademicCalendar.academic_year.desc(), Program.name, CourseOffering.professional_year))).all()
    return [{"calendar_id": str(c), "academic_year": ay, "program_id": str(p), "program": pn, "professional_year": y, "professional_year_label": YEAR_LABELS[y], "offerings": n} for c, ay, p, pn, y, n in rows]


@router.get("/results/coe/students")
async def coe_students(calendar_id: UUID, program_id: UUID, professional_year: int, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    enrollments = (await db.execute(
        select(StudentEnrollment).options(selectinload(StudentEnrollment.student), selectinload(StudentEnrollment.offering).selectinload(CourseOffering.course))
        .join(CourseOffering, CourseOffering.id == StudentEnrollment.offering_id)
        .where(_group_offerings(calendar_id, program_id, professional_year), StudentEnrollment.status == "approved"))).scalars().all()
    attempts = await ug.load_attempts(db, list({e.student_id for e in enrollments}), professional_year)
    this_key = await ug._calendar_key(db, calendar_id)
    results = {r.student_id: r for r in (await db.execute(select(UgYearResult).where(UgYearResult.calendar_id == calendar_id, UgYearResult.program_id == program_id,
                                                                                   UgYearResult.professional_year == professional_year))).scalars().all()}
    by: dict = {}
    for e in enrollments:
        s = by.setdefault(e.student_id, {"student": e.student, "total": 0, "done": 0, "pending": []})
        s["total"] += 1
        if any(a["offering_id"] == e.offering_id for a in attempts.get(e.student_id, [])):
            s["done"] += 1
        else:
            s["pending"].append(e.offering.course.course_number)
    out = []
    for sid, s in by.items():
        r, ready = results.get(sid), s["total"] > 0 and s["done"] == s["total"]
        state = ug_rules.evaluate_year(professional_year, [a for a in attempts.get(sid, []) if a["cal"] <= this_key]) if ready else None
        counts = {k: sum(1 for a in state["chain"].values() if a["status"] == k) for k in ("F", "P", "AB")} if state else {}
        out.append({"student_id": str(sid), "name": s["student"].full_name, "roll_no": s["student"].student_roll, "courses_total": s["total"], "courses_finalized": s["done"],
                    "pending_courses": sorted(s["pending"]), "ready": ready, "failed_courses": counts.get("F") if state else None, "p_courses": counts.get("P") if state else None,
                    "ab_courses": counts.get("AB") if state else None, "preview_outcome": state["outcome"] if state else None,
                    "result": {"id": str(r.id), "status": r.status, "outcome": r.outcome, "version": r.version, "gpa": _gpa_text(r.gpa)} if r else None})
    return sorted(out, key=lambda x: (x["roll_no"] or "", x["name"] or ""))


def _snapshot(lines: list, obligations: list) -> dict:
    return {"courses": [{c.name: (str(v) if isinstance(v, (Decimal, UUID)) else v) for c in UgYearResultCourse.__table__.columns for v in [getattr(ln, c.name)]} for ln in lines], "obligations": obligations}


async def _compile_one(db: AsyncSession, coe: User, body: CompileIn, student_id: UUID) -> UgYearResult:
    student, program = await _ug_student(db, student_id)
    if program.id != body.program_id:
        raise HTTPException(400, "The student does not belong to the selected programme.")
    enrollments = (await db.execute(
        select(StudentEnrollment).options(selectinload(StudentEnrollment.offering).selectinload(CourseOffering.course))
        .join(CourseOffering, CourseOffering.id == StudentEnrollment.offering_id)
        .where(StudentEnrollment.student_id == student_id, StudentEnrollment.status == "approved", _group_offerings(body.calendar_id, body.program_id, body.professional_year)))).scalars().all()
    if not enrollments:
        raise HTTPException(400, "The student has no course of this professional year in this academic year.")
    attempts = (await ug.load_attempts(db, [student_id], body.professional_year)).get(student_id, [])
    this_key = await ug._calendar_key(db, body.calendar_id)
    done = {a["offering_id"] for a in attempts if a["cal"] == this_key}
    missing = sorted(e.offering.course.course_number for e in enrollments if e.offering_id not in done)
    if missing:
        raise HTTPException(409, f"Finalised UG gradesheets (with the theory marks) are still pending for: {', '.join(missing)}.")
    existing = (await db.execute(select(UgYearResult).where(UgYearResult.student_id == student_id, UgYearResult.calendar_id == body.calendar_id,
                                                           UgYearResult.professional_year == body.professional_year).with_for_update())).scalar_one_or_none()
    if existing and existing.status == "published" and existing.outcome == "pass":
        raise HTTPException(409, "This result is already published with every course passed; there is nothing to recompile.")
    upto = [a for a in attempts if a["cal"] <= this_key]
    state = ug_rules.evaluate_year(body.professional_year, upto)
    courses = {c.id: c for c in (await db.execute(select(Course).where(Course.id.in_(list(state["chain"]))))).scalars().all()}
    lines = []
    for n, (course_id, a) in enumerate(sorted(state["chain"].items(), key=lambda kv: courses[kv[0]].course_number)):
        entry, sheet, o, course = a["entry"], a["sheet"], a["outcome"], courses[course_id]
        marks = ug.entry_marks(sheet, entry)
        comps = {c.code: c for c in sheet.components}
        su = o.status in ug_calc.SU_STATUSES or course.credit_type == "non_credit"          # non-credit (S / US / F / P / AB): no credits, no grade point, never in the GPA
        credits = None if su else Decimal(course.total_credits)
        gp = None if su else o.grade_point
        grace = a.get("grace") or {}
        lines.append(UgYearResultCourse(
            offering_id=a["offering_id"], course_id=course_id, gradesheet_id=sheet.id, entry_id=entry.id, course_number=course.course_number, course_title=course.title, status=o.status,
            marks={c: {"marks": None if v is None else str(v), "max": str(comps[c].max_marks)} for c, v in marks.items()} if o.status in ("pass", "F") and not entry.is_absent else {},
            internal_20=o.internal_20, practical_40=o.practical_40, theory_papers_40=o.theory_papers_40, theory_60=o.theory_60, total_100=o.total_100, percent=o.percent, grade_point=gp,
            credits=credits, credit_points=None if gp is None else gp * credits, practical_pass=o.practical_pass, theory_pass=o.theory_pass, course_pass=o.course_pass,
            attempt_kind=sheet.gradesheet_type, attempt_no=sorted({x["cal"] for x in upto if x["course_id"] == course_id}).index(a["cal"]) + 1, calendar_id=a["calendar_id"], sort_order=n,
            grace_theory=grace.get("theory"), grace_practical=grace.get("practical"), moderation_proposal_id=grace.get("proposal_id"), ncc=bool(a.get("ncc"))))
    cal = await db.get(AcademicCalendar, body.calendar_id)
    owed = await _owed(db, state)
    graded = [ln for ln in lines if ln.credits is not None]       # S / US lines are outside the GPA and the credit totals
    gpa = ug_rules.year_gpa([{"credits": ln.credits, "grade_point": ln.grade_point} for ln in graded]) if ug_rules.gpa_applicable(state["outcome"]) and graded else None
    snap = dict(outcome=state["outcome"], status="compiled", student_name=student.full_name, student_roll=student.student_roll, program_name=program.name,
                academic_year=cal.academic_year if cal else None, compiled_by=coe.id, compiled_at=datetime.now(timezone.utc), obligations=owed, gpa=gpa,
                total_credits=sum((ln.credits for ln in graded), Decimal(0)) if gpa is not None else None,
                total_credit_points=sum((ln.credit_points for ln in graded), Decimal(0)) if gpa is not None else None)
    if existing:
        old_lines = list((await db.execute(select(UgYearResultCourse).where(UgYearResultCourse.result_id == existing.id))).scalars().all())
        db.add(UgYearResultVersion(result_id=existing.id, version=existing.version, outcome=existing.outcome, status=existing.status, gpa=existing.gpa, snapshot=_snapshot(old_lines, existing.obligations or []),
                                   compiled_at=existing.compiled_at, published_at=existing.published_at))
        await db.execute(UgYearResultCourse.__table__.delete().where(UgYearResultCourse.result_id == existing.id))
        for k, v in snap.items():
            setattr(existing, k, v)
        existing.status, existing.published_at, existing.published_by = "compiled", None, None
        existing.version = (existing.version or 1) + 1
        result = existing
    else:
        result = UgYearResult(student_id=student_id, program_id=body.program_id, calendar_id=body.calendar_id, professional_year=body.professional_year, version=1, **snap)
        db.add(result)
    await db.flush()
    for ln in lines:
        ln.result_id = result.id
        db.add(ln)
    ug.audit(db, coe, "ug.result.compile", "ug_year_result", result.id, {"student_id": str(student_id), "professional_year": body.professional_year, "outcome": result.outcome, "version": result.version,
                                                                         "f_courses": state["f_count"], "owed": [o["kind"] for o in owed]})
    await db.flush()
    return result


@router.post("/results/coe/compile")
async def coe_compile(body: CompileIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    """Compile the professional-year result of each student from the LATEST approved gradesheet of each course (new, revised or make-up): `pass` when every course passed (with the
    year GPA), `withheld` while a P / F / AB is still to be cleared, `repeat_year` when the whole year must be repeated. Per-student failures are reported and never block the rest."""
    coe = user
    compiled, errors = [], []
    for sid in dict.fromkeys(body.student_ids):
        try:
            r = await _compile_one(db, coe, body, sid)
            await db.commit()
            compiled.append({"student_id": str(sid), "result_id": str(r.id), "outcome": r.outcome, "version": r.version})
        except HTTPException as exc:
            await db.rollback()
            errors.append({"student_id": str(sid), "detail": exc.detail})
    return {"compiled": compiled, "errors": errors}


async def _moderation_gate(db: AsyncSession, r: UgYearResult) -> tuple:
    """Publication gate -> (refusal or None, legacy, basis). The Incharge Academic Cell (UG) decides per batch (`ams_ug_batch_reviews`): `cleared` = returned to the CoE without
    moderation (publish), `in_moderation` = sent to the Moderation Committee (publish only after the Dean's final approval, with grace or zero grace, AND a recompile after that
    approval so the approved grace is in the result); anything else (never forwarded, with the Incharge, a recall requested) is refused.
    Transition (docs/UG_EXPANSION_IMPLEMENTATION_STATUS.md §6): a result that was ALREADY PUBLISHED before its batch had a Dean-approved moderation (necessarily before
    moderation became mandatory - this gate admits no other first publication) may be republished after a supplementary / make-up recompile without moderation: its
    original examination was published long ago and there is nothing left to moderate. Such a republication is audited as `legacy`. A first publication never is."""
    college_id = (await db.execute(select(User.college_id).where(User.id == r.student_id))).scalar_one_or_none()      # the batch is the student's COLLEGE's batch
    if college_id is None:
        return "The student has no college recorded, so the batch of this result cannot be found. Set the student's college first.", False, ""
    c = (await db.execute(select(UgModerationCommittee).where(UgModerationCommittee.calendar_id == r.calendar_id, UgModerationCommittee.program_id == r.program_id,
                                                              UgModerationCommittee.professional_year == r.professional_year, UgModerationCommittee.college_id == college_id))).scalar_one_or_none()
    moderated_at = c.moderated_at if c is not None and c.status == "moderated" else None
    first = min((at for _, at in await ug.result_publications(db, UgYearResult.id == r.id)), default=None)
    if first is not None and (moderated_at is None or first < moderated_at):
        return None, True, "legacy_republication"
    state = (await db.execute(select(UgBatchReview.state).where(UgBatchReview.calendar_id == r.calendar_id, UgBatchReview.program_id == r.program_id,
                                                               UgBatchReview.professional_year == r.professional_year, UgBatchReview.college_id == college_id))).scalar_one_or_none()
    if state == "cleared":
        return None, False, "no_moderation"
    if state is None:
        return "The batch has not been forwarded to the Incharge Academic Cell (UG) yet: forward it before publishing.", False, ""
    if state == "with_incharge":
        return "The Incharge Academic Cell (UG) has not decided yet whether this batch goes to moderation.", False, ""
    if state == "recall_requested":
        return "The Incharge has asked for this batch back: accept or reject the request before publishing.", False, ""
    if moderated_at is None:
        return "Moderation is pending: the result can be published only after the Moderation Committee's Dean approval for this batch.", False, ""
    if r.compiled_at is None or r.compiled_at < moderated_at:
        return "Recompile this result after the moderation approval before publishing it.", False, ""
    return None, False, "moderated"


@router.post("/results/coe/publish")
async def coe_publish(body: PublishIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    """Publish compiled results (withheld ones too: what the student sees is decided by app.core.ug_visibility). No promotion / release side effect."""
    published, errors = [], []
    for rid in body.result_ids:
        r = (await db.execute(select(UgYearResult).where(UgYearResult.id == rid).with_for_update())).scalar_one_or_none()
        if not r:
            errors.append({"result_id": str(rid), "detail": "Result not found."})
        elif r.status == "published":
            errors.append({"result_id": str(rid), "detail": "Already published."})
        elif (gate := await _moderation_gate(db, r))[0] is not None:
            errors.append({"result_id": str(rid), "detail": gate[0]})
        else:
            r.status, r.published_by, r.published_at = "published", user.id, datetime.now(timezone.utc)
            ug.audit(db, user, "ug.result.publish", "ug_year_result", r.id, {"student_id": str(r.student_id), "professional_year": r.professional_year, "outcome": r.outcome, "version": r.version,
                                                                         "moderation": gate[2]})
            ug.notify(db, r.student_id, "Result published", f"Your {YEAR_LABELS[r.professional_year]} result has been published.", "ug_year_result", r.id)
            published.append(str(rid))
    await db.commit()
    return {"published": published, "errors": errors}


def _course_dict(c: UgYearResultCourse, academic_year: Optional[str] = None) -> dict:
    return {"course_number": c.course_number, "course_title": c.course_title, "status": c.status, "internal_20": ug_calc.display3(c.internal_20), "practical_40": ug_calc.display3(c.practical_40),
            "theory_papers_40": ug_calc.display3(c.theory_papers_40), "theory_60": ug_calc.display3(c.theory_60), "total_100": ug_calc.display3(c.total_100),
            "percent": ug_calc.display2(c.percent), "grade_point": None if c.grade_point is None else ug_rules.show3(c.grade_point), "credits": None if c.credits is None else float(c.credits),
            "practical_pass": c.practical_pass, "theory_pass": c.theory_pass, "course_pass": c.course_pass, "marks": c.marks,
            "attempt_kind": c.attempt_kind, "attempt_no": c.attempt_no, "academic_year": academic_year, "non_credit": c.status in ug_calc.SU_STATUSES or c.credits is None, "ncc": c.ncc,
            "grace_theory": ug_calc.display2(c.grace_theory), "grace_practical": ug_calc.display2(c.grace_practical)}


async def _load_result(db: AsyncSession, rid: UUID) -> Optional[UgYearResult]:
    return (await db.execute(select(UgYearResult).where(UgYearResult.id == rid).execution_options(populate_existing=True))).scalar_one_or_none()


async def _result_courses(db: AsyncSession, r: UgYearResult) -> list:
    return list((await db.execute(select(UgYearResultCourse).where(UgYearResultCourse.result_id == r.id).order_by(UgYearResultCourse.sort_order))).scalars().all())


async def _course_dicts(db: AsyncSession, r: UgYearResult, *, marks: bool) -> list:
    lines = await _result_courses(db, r)
    cal = {c.id: c.academic_year for c in (await db.execute(select(AcademicCalendar).where(AcademicCalendar.id.in_({ln.calendar_id for ln in lines if ln.calendar_id})))).scalars().all()} if lines else {}
    return [{k: v for k, v in _course_dict(ln, cal.get(ln.calendar_id)).items() if marks or k != "marks"} for ln in lines]


def _head(r: UgYearResult) -> dict:
    return {"id": str(r.id), "student_id": str(r.student_id), "student_name": r.student_name, "student_roll": r.student_roll, "program": r.program_name, "academic_year": r.academic_year,
            "professional_year": r.professional_year, "professional_year_label": YEAR_LABELS[r.professional_year], "status": r.status, "version": r.version,
            "compiled_at": _iso(r.compiled_at), "published_at": _iso(r.published_at)}


async def _student_view(db: AsyncSession, r: UgYearResult, cgpa_text: Optional[str]) -> dict:
    """One published result as the STUDENT may see it (the isolated policy decides status / course detail / what is owed)."""
    pol = student_view_policy(r.outcome)
    item = {k: v for k, v in _head(r).items() if k not in ("student_id", "compiled_at")}
    item["outcome"] = r.outcome if pol["show_status"] else None
    item["progression_allowed"] = r.outcome == "pass"
    item["courses"] = await _course_dicts(db, r, marks=False) if pol["show_courses"] else None
    item["owed"] = (r.obligations or []) if pol["show_courses"] else None
    item["gpa"] = _gpa_text(r.gpa) if r.outcome == "pass" else None
    item["cgpa"] = cgpa_text if r.outcome == "pass" else None
    return item


@router.get("/results/mine")
async def my_results(db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.STUDENT))):
    """The student's OWN published professional-year results, filtered by the isolated visibility policy (app.core.ug_visibility). Unpublished results never appear. GPA and CGPA
    (the simple average of the published year GPAs, from the second professional year on) are shown to 3 decimals, only on a passed year."""
    rows = (await db.execute(select(UgYearResult).where(UgYearResult.student_id == user.id, UgYearResult.status == "published")
                             .order_by(UgYearResult.professional_year, UgYearResult.published_at))).scalars().all()
    gpas = await _published_gpas(db, user.id)
    out = []
    for r in rows:
        upto = [g_ for y, g_ in gpas if y <= r.professional_year]
        out.append(await _student_view(db, r, _gpa_text(ug_rules.cgpa(upto))))
    return out


@router.get("/results/{result_id}")
async def result_detail(result_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Staff (CoE / Super Admin / the Incharge Academic Cell of the programme): the full result with every course, the obligations and the superseded versions. A student: only their
    own PUBLISHED result, policy-filtered."""
    r = await _load_result(db, result_id)
    if not r:
        raise HTTPException(404, "Result not found.")
    if user.active_role == UserRole.STUDENT:
        if r.student_id != user.id or r.status != "published":
            raise HTTPException(404, "Result not found.")
        gpas = await _published_gpas(db, user.id)
        return await _student_view(db, r, _gpa_text(ug_rules.cgpa([g_ for y, g_ in gpas if y <= r.professional_year])))
    if user.active_role not in _STAFF_RESULT_ROLES or not _in_scope(user, await db.get(Program, r.program_id)):
        raise HTTPException(404, "Result not found.")
    versions = (await db.execute(select(UgYearResultVersion).where(UgYearResultVersion.result_id == r.id).order_by(UgYearResultVersion.version))).scalars().all()
    gpas = await _published_gpas(db, r.student_id)
    return {**_head(r), "outcome": r.outcome, "gpa": _gpa_text(r.gpa), "cgpa": _gpa_text(ug_rules.cgpa([g_ for y, g_ in gpas if y <= r.professional_year])) if r.gpa is not None else None,
            "total_credits": None if r.total_credits is None else float(r.total_credits), "owed": r.obligations or [], "courses": await _course_dicts(db, r, marks=True),
            "versions": [{"version": v.version, "outcome": v.outcome, "status": v.status, "gpa": _gpa_text(v.gpa), "compiled_at": _iso(v.compiled_at), "published_at": _iso(v.published_at),
                          "superseded_at": _iso(v.superseded_at), "courses": v.snapshot.get("courses", [])} for v in versions]}


# ── Whole-year repeat limits: report and Super Admin overrides ───────────────

@router.get("/repeat-limits/report")
async def repeat_limit_report(db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.SUPER_ADMIN, _COE))):
    """Read-only impact report: every UG student who has a whole-year repeat event, with the derived counts and whether the limits block a repeat - run it before
    switching UG_REPEAT_LIMITS_ENFORCED on."""
    ids = list((await db.execute(select(User.id).join(Program, Program.id == User.program_id).where(Program.level == "UG", student_user_clause()))).scalars().all())
    rs = await ug.repeat_status(db, ids) if ids else {}
    names = {u.id: u for u in (await db.execute(select(User).where(User.id.in_(ids)))).scalars().all()} if ids else {}
    rows = [{"student_id": str(sid), "name": names[sid].full_name, "roll": names[sid].student_roll, **_repeat_dict(v)} for sid, v in rs.items() if v["usage"]["total"] or v["blocked"]]
    return {"enforced": settings.UG_REPEAT_LIMITS_ENFORCED, "year_limit": settings.UG_YEAR_REPEAT_LIMIT, "lifecycle_limit": settings.UG_LIFECYCLE_REPEAT_LIMIT, "students": rows}


class OverrideIn(BaseModel):
    student_id: UUID
    scope: str
    professional_year: Optional[int] = None
    additional_repeats: int = 1
    reason: str

    @field_validator("reason")
    @classmethod
    def _reason(cls, v: str) -> str:
        if len((v or "").strip()) < 10:
            raise ValueError("A reason of at least 10 characters is required.")
        return v.strip()


class RevokeIn(BaseModel):
    reason: str

    @field_validator("reason")
    @classmethod
    def _reason(cls, v: str) -> str:
        if len((v or "").strip()) < 10:
            raise ValueError("A reason of at least 10 characters is required.")
        return v.strip()


@router.post("/repeat-overrides", status_code=201)
async def create_repeat_override(body: OverrideIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.SUPER_ADMIN))):
    """Super Admin: allow additional whole-year repeat(s) for ONE student - for one professional year (`scope`='year') or the lifecycle limit (`scope`='lifecycle').
    The derived repeat count is never changed or reset; the allowance grows. Audited (actor, time, student, scope, reason)."""
    await _ug_student(db, body.student_id)
    if body.scope not in ("year", "lifecycle"):
        raise HTTPException(422, "Scope must be 'year' or 'lifecycle'.")
    if (body.scope == "year") != (body.professional_year in (1, 2, 3, 4)) or (body.scope == "lifecycle" and body.professional_year is not None):
        raise HTTPException(422, "A 'year' override needs the professional year (1-4); a 'lifecycle' override has none.")
    if not 1 <= body.additional_repeats <= 4:
        raise HTTPException(422, "Additional repeats must be between 1 and 4.")
    o = UgRepeatOverride(student_id=body.student_id, scope=body.scope, professional_year=body.professional_year, additional_repeats=body.additional_repeats,
                         reason=body.reason, authorised_by=user.id)
    db.add(o)
    await db.flush()
    ug.audit(db, user, "ug.repeat_override.create", "ug_repeat_override", o.id, {"student_id": str(body.student_id), "scope": body.scope,
             "professional_year": body.professional_year, "additional_repeats": body.additional_repeats, "reason": body.reason})
    await db.commit()
    return {"id": str(o.id)}


@router.post("/repeat-overrides/{override_id}/revoke")
async def revoke_repeat_override(override_id: UUID, body: RevokeIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.SUPER_ADMIN))):
    o = (await db.execute(select(UgRepeatOverride).where(UgRepeatOverride.id == override_id).with_for_update())).scalar_one_or_none()
    if not o:
        raise HTTPException(404, "Override not found.")
    if o.revoked_at is not None:
        raise HTTPException(409, "This override is already revoked.")
    o.revoked_at, o.revoked_by, o.revoke_reason = datetime.now(timezone.utc), user.id, body.reason
    ug.audit(db, user, "ug.repeat_override.revoke", "ug_repeat_override", o.id, {"student_id": str(o.student_id), "reason": body.reason})
    await db.commit()
    return {"message": "Override revoked."}
