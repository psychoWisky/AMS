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
from app.core import ug, ug_calc
from app.core.dependencies import get_current_user, require_roles, student_user_clause
from app.core.student_scope import INCHARGE_SCOPE_ROLES, incharge_can_access_program, incharge_scope_clause, incharge_scopes_held
from app.core.ug_visibility import student_view_policy
from app.db.base import get_db
from app.models.academic import AcademicCalendar
from app.models.course import Course, CourseOffering
from app.models.enrollment import StudentEnrollment
from app.models.grading import GradeEntry, GradeEntryMark, GradeSheet
from app.models.ug import YEAR_LABELS, UgEntryOutcome, UgYearAssignment, UgYearResult, UgYearResultCourse
from app.models.user import Program, User, UserRole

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


@router.get("/students")
async def ug_students(program_id: Optional[UUID] = None, professional_year: Optional[int] = None, unassigned: bool = False, q: Optional[str] = None,
                      db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_ASSIGN_ROLES))):
    stmt = (select(User, UgYearAssignment.professional_year, Program.name).join(Program, Program.id == User.program_id)
            .outerjoin(UgYearAssignment, UgYearAssignment.student_id == User.id)
            .where(Program.level == "UG", student_user_clause()).order_by(User.student_roll, User.first_name).limit(500))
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
             "professional_year": y, "professional_year_label": YEAR_LABELS.get(y) if y else None} for u, y, pname in (await db.execute(stmt)).all()]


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


async def _finalized_outcomes(db: AsyncSession, offering_ids: list, student_ids: list) -> dict:
    """(offering_id, student_id) -> (GradeEntry, GradeSheet, UgEntryOutcome) from the FINALISED (CoE-approved) UG gradesheet of the offering."""
    if not offering_ids or not student_ids:
        return {}
    rows = (await db.execute(
        select(GradeEntry, GradeSheet, UgEntryOutcome).join(GradeSheet, GradeSheet.id == GradeEntry.sheet_id).join(UgEntryOutcome, UgEntryOutcome.entry_id == GradeEntry.id)
        .where(GradeSheet.scheme == "ug", GradeSheet.status == "approved", GradeSheet.offering_id.in_(offering_ids), GradeEntry.student_id.in_(student_ids))
        .options(selectinload(GradeEntry.marks), selectinload(GradeEntry.sheet).selectinload(GradeSheet.components))
        .order_by(GradeSheet.finalized_at.asc()))).all()
    return {(s.offering_id, e.student_id): (e, s, o) for e, s, o in rows}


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
    finalized = await _finalized_outcomes(db, list({e.offering_id for e in enrollments}), list({e.student_id for e in enrollments}))
    results = {r.student_id: r for r in (await db.execute(select(UgYearResult).where(UgYearResult.calendar_id == calendar_id, UgYearResult.program_id == program_id,
                                                                                   UgYearResult.professional_year == professional_year))).scalars().all()}
    by: dict = {}
    for e in enrollments:
        s = by.setdefault(e.student_id, {"student": e.student, "total": 0, "done": 0, "pending": [], "failed": 0})
        s["total"] += 1
        hit = finalized.get((e.offering_id, e.student_id))
        if hit:
            s["done"] += 1
            s["failed"] += 0 if hit[2].course_pass else 1
        else:
            s["pending"].append(e.offering.course.course_number)
    out = []
    for sid, s in by.items():
        r = results.get(sid)
        out.append({"student_id": str(sid), "name": s["student"].full_name, "roll_no": s["student"].student_roll, "courses_total": s["total"], "courses_finalized": s["done"],
                    "pending_courses": sorted(s["pending"]), "ready": s["total"] > 0 and s["done"] == s["total"], "failed_courses": s["failed"] if s["done"] == s["total"] else None,
                    "result": {"id": str(r.id), "status": r.status, "outcome": r.outcome, "version": r.version} if r else None})
    return sorted(out, key=lambda x: (x["roll_no"] or "", x["name"] or ""))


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
    finalized = await _finalized_outcomes(db, [e.offering_id for e in enrollments], [student_id])
    missing = sorted(e.offering.course.course_number for e in enrollments if (e.offering_id, student_id) not in finalized)
    if missing:
        raise HTTPException(409, f"Finalised UG gradesheets (with the theory marks) are still pending for: {', '.join(missing)}.")
    existing = (await db.execute(select(UgYearResult).where(UgYearResult.student_id == student_id, UgYearResult.calendar_id == body.calendar_id,
                                                           UgYearResult.professional_year == body.professional_year).with_for_update())).scalar_one_or_none()
    if existing and existing.status == "published":
        raise HTTPException(409, "This result is already published and cannot be recompiled (release / re-examination rules are pending AVFU).")
    lines, failed = [], 0
    for n, e in enumerate(sorted(enrollments, key=lambda x: x.offering.course.course_number)):
        entry, sheet, o = finalized[(e.offering_id, student_id)]
        marks = ug.entry_marks(sheet, entry)
        comps = {c.code: c for c in sheet.components}
        failed += 0 if o.course_pass else 1
        lines.append(UgYearResultCourse(
            offering_id=e.offering_id, course_id=e.offering.course_id, gradesheet_id=sheet.id, entry_id=entry.id, course_number=e.offering.course.course_number, course_title=e.offering.course.title,
            marks={c: {"marks": None if v is None else str(v), "max": str(comps[c].max_marks)} for c, v in marks.items()},
            internal_20=o.internal_20, practical_40=o.practical_40, theory_papers_40=o.theory_papers_40, theory_60=o.theory_60, total_100=o.total_100,
            practical_pass=o.practical_pass, theory_pass=o.theory_pass, course_pass=o.course_pass, sort_order=n))
    cal = await db.get(AcademicCalendar, body.calendar_id)
    snap = dict(outcome="withheld" if failed else "pass", status="compiled", student_name=student.full_name, student_roll=student.student_roll, program_name=program.name,
                academic_year=cal.academic_year if cal else None, compiled_by=coe.id, compiled_at=datetime.now(timezone.utc))
    if existing:
        await db.execute(UgYearResultCourse.__table__.delete().where(UgYearResultCourse.result_id == existing.id))
        for k, v in snap.items():
            setattr(existing, k, v)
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
                                                                         "failed_courses": failed})
    await db.flush()
    return result


@router.post("/results/coe/compile")
async def coe_compile(body: CompileIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    """Compile the professional-year result of each student: `withheld` when ANY course failed (theory < 30/60 or practical < 20/40), else `pass`. Per-student failures are
    reported and never block the rest."""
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
        else:
            r.status, r.published_by, r.published_at = "published", user.id, datetime.now(timezone.utc)
            ug.audit(db, user, "ug.result.publish", "ug_year_result", r.id, {"student_id": str(r.student_id), "professional_year": r.professional_year, "outcome": r.outcome, "version": r.version})
            ug.notify(db, r.student_id, "Result published", f"Your {YEAR_LABELS[r.professional_year]} result has been published.", "ug_year_result", r.id)
            published.append(str(rid))
    await db.commit()
    return {"published": published, "errors": errors}


def _course_dict(c: UgYearResultCourse) -> dict:
    return {"course_number": c.course_number, "course_title": c.course_title, "internal_20": ug_calc.display2(c.internal_20), "practical_40": ug_calc.display2(c.practical_40),
            "theory_papers_40": ug_calc.display2(c.theory_papers_40), "theory_60": ug_calc.display2(c.theory_60), "total_100": ug_calc.display2(c.total_100),
            "practical_pass": c.practical_pass, "theory_pass": c.theory_pass, "course_pass": c.course_pass, "marks": c.marks}


async def _load_result(db: AsyncSession, rid: UUID) -> Optional[UgYearResult]:
    return (await db.execute(select(UgYearResult).where(UgYearResult.id == rid).execution_options(populate_existing=True))).scalar_one_or_none()


async def _result_courses(db: AsyncSession, r: UgYearResult) -> list:
    return list((await db.execute(select(UgYearResultCourse).where(UgYearResultCourse.result_id == r.id).order_by(UgYearResultCourse.sort_order))).scalars().all())


def _head(r: UgYearResult) -> dict:
    return {"id": str(r.id), "student_id": str(r.student_id), "student_name": r.student_name, "student_roll": r.student_roll, "program": r.program_name, "academic_year": r.academic_year,
            "professional_year": r.professional_year, "professional_year_label": YEAR_LABELS[r.professional_year], "status": r.status, "version": r.version,
            "compiled_at": _iso(r.compiled_at), "published_at": _iso(r.published_at)}


@router.get("/results/mine")
async def my_results(db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.STUDENT))):
    """The student's OWN published professional-year results, filtered by the isolated visibility policy (app.core.ug_visibility). Unpublished results never appear."""
    rows = (await db.execute(select(UgYearResult).where(UgYearResult.student_id == user.id, UgYearResult.status == "published")
                             .order_by(UgYearResult.professional_year, UgYearResult.published_at))).scalars().all()
    out = []
    for r in rows:
        pol = student_view_policy(r.outcome)
        item = {k: v for k, v in _head(r).items() if k not in ("student_id", "compiled_at")}
        item["outcome"] = r.outcome if pol["show_status"] else None
        item["courses"] = [{k: v for k, v in _course_dict(c).items() if k != "marks"} for c in await _result_courses(db, r)] if pol["show_courses"] else None
        out.append(item)
    return out


@router.get("/results/{result_id}")
async def result_detail(result_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Staff (CoE / Super Admin / the Incharge Academic Cell of the programme): the full result with every course. A student: only their own PUBLISHED result, policy-filtered."""
    r = await _load_result(db, result_id)
    if not r:
        raise HTTPException(404, "Result not found.")
    if user.active_role == UserRole.STUDENT:
        if r.student_id != user.id or r.status != "published":
            raise HTTPException(404, "Result not found.")
        pol = student_view_policy(r.outcome)
        return {**{k: v for k, v in _head(r).items() if k not in ("student_id", "compiled_at")}, "outcome": r.outcome if pol["show_status"] else None,
                "courses": [{k: v for k, v in _course_dict(c).items() if k != "marks"} for c in await _result_courses(db, r)] if pol["show_courses"] else None}
    if user.active_role not in _STAFF_RESULT_ROLES or not _in_scope(user, await db.get(Program, r.program_id)):
        raise HTTPException(404, "Result not found.")
    return {**_head(r), "outcome": r.outcome, "courses": [_course_dict(c) for c in await _result_courses(db, r)]}
