"""SAP Administrator: academic foundations (programme structures, batches, student assignment, progression, batch corrections).

Every route requires a SAP-scoped SAP Administrator session (`require_sap_admin`); nothing here is reachable from AMS or by a SAP student."""
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import require_sap_admin, student_user_clause
from app.core.sap import batches, progression, structures
from app.core.sap.common import sap_txn
from app.core.sap.sap_audit import audit
from app.db.base import get_db
from app.models.academic import AcademicCalendar, Semester
from app.models.sap import (
    Batch, BatchCorrection, ProgrammeStructure, ProgrammeTerm, SemesterAdmission, StudentProfile, StudentProgression,
)
from app.models.user import College, Program, User

router = APIRouter(prefix="/sap/admin", tags=["SAP Admin - foundations"])


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TermIn(_In):
    sequence_no: int
    year_no: int
    term_in_year: int
    label: str
    duration_months: Optional[int] = None
    is_final: bool = False


class StructureCreate(_In):
    programme_id: UUID
    name: str = Field(min_length=1, max_length=120)
    terms: List[TermIn]


class TermsReplace(_In):
    terms: List[TermIn]


class TermLabel(_In):
    label: str


class BatchCreate(_In):
    programme_id: UUID
    admission_calendar_id: UUID
    name: str = Field(min_length=1, max_length=120)


class AssignItem(_In):
    student_id: UUID


class AssignBody(_In):
    items: List[AssignItem] = Field(min_length=1, max_length=500)
    batch_id: UUID
    structure_id: UUID
    term_id: UUID
    reason: Optional[str] = None
    ams_semester_id: Optional[UUID] = None       # Master's / PhD: the AMS semester the initial placement covers (validated, never guessed)


class CorrectProgression(_In):
    term_id: UUID
    reason: str


class CorrectionCreate(_In):
    student_id: UUID
    to_batch_id: UUID
    reason: str


class Decision(_In):
    remark: Optional[str] = None


def _iso(dt):
    return dt.isoformat() if dt else None


def _term_dict(t: ProgrammeTerm) -> dict:
    return {"id": str(t.id), "sequence_no": t.sequence_no, "year_no": t.year_no, "term_in_year": t.term_in_year, "label": t.label,
            "duration_months": t.duration_months, "is_final": t.is_final}


async def _structure_dict(db: AsyncSession, s: ProgrammeStructure, with_terms: bool = True) -> dict:
    d = {"id": str(s.id), "programme_id": str(s.programme_id), "name": s.name, "version": s.version, "status": s.status,
         "created_at": _iso(s.created_at), "activated_at": _iso(s.activated_at),
         "bound_students": (await db.execute(select(func.count()).select_from(StudentProfile).where(StudentProfile.structure_id == s.id))).scalar_one()}
    if with_terms:
        d["terms"] = [_term_dict(t) for t in await structures.terms_of(db, s.id)]
    return d


def _batch_dict(b: Batch) -> dict:
    return {"id": str(b.id), "programme_id": str(b.programme_id), "admission_calendar_id": str(b.admission_calendar_id), "name": b.name, "status": b.status}


# ── lookups (read-only; SAP never reads AMS endpoints) ──────────────────────────────────────────────────────────────────

@router.get("/lookups/programmes")
async def lookup_programmes(db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    rows = (await db.execute(select(Program).where(Program.is_active.is_(True)).order_by(Program.name))).scalars().all()
    return [{"id": str(p.id), "name": p.name, "code": p.code, "level": p.level} for p in rows]


@router.get("/lookups/colleges")
async def lookup_colleges(db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    rows = (await db.execute(select(College).order_by(College.name))).scalars().all()
    return [{"id": str(c.id), "name": c.name} for c in rows]


@router.get("/lookups/calendars")
async def lookup_calendars(db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    rows = (await db.execute(select(AcademicCalendar).order_by(AcademicCalendar.start_date.desc()))).scalars().all()
    return [{"id": str(c.id), "name": c.name, "academic_year": c.academic_year, "status": c.status} for c in rows]


@router.get("/lookups/ams-semesters")
async def lookup_ams_semesters(calendar_id: Optional[UUID] = None, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """AMS calendar semesters (read-only), for choosing the AMS semester of a window or of a student's position."""
    q = select(Semester, AcademicCalendar).join(AcademicCalendar, AcademicCalendar.id == Semester.calendar_id).order_by(AcademicCalendar.start_date.desc(), Semester.start_date)
    q = q.where(Semester.sem_type != "ug")                    # the UG session container is never a SAP / PG semester
    if calendar_id:
        q = q.where(Semester.calendar_id == calendar_id)
    return [{"id": str(s.id), "name": s.name, "sem_type": s.sem_type, "calendar_id": str(c.id), "academic_year": c.academic_year} for s, c in (await db.execute(q)).all()]


# ── programme structures ────────────────────────────────────────────────────────────────────────────────────────────────

@router.get("/programme-structures")
async def list_structures(programme_id: Optional[UUID] = None, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    q = select(ProgrammeStructure).order_by(ProgrammeStructure.programme_id, ProgrammeStructure.name, ProgrammeStructure.version.desc())
    if programme_id:
        q = q.where(ProgrammeStructure.programme_id == programme_id)
    return [await _structure_dict(db, s, with_terms=False) for s in (await db.execute(q)).scalars().all()]


@router.post("/programme-structures", status_code=201)
async def create_structure(body: StructureCreate, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        s = await structures.create_structure(db, user, body.programme_id, body.name, [t.model_dump() for t in body.terms])
        await db.commit()
    return await _structure_dict(db, s)


@router.get("/programme-structures/{structure_id}")
async def get_structure(structure_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    return await _structure_dict(db, await structures.get(db, structure_id))


@router.put("/programme-structures/{structure_id}/terms")
async def replace_terms(structure_id: UUID, body: TermsReplace, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        s = await structures.replace_terms(db, user, structure_id, [t.model_dump() for t in body.terms])
        await db.commit()
    return await _structure_dict(db, s)


@router.post("/programme-structures/{structure_id}/activate")
async def activate_structure(structure_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        s = await structures.activate(db, user, structure_id)
        await db.commit()
    return await _structure_dict(db, s)


@router.post("/programme-structures/{structure_id}/clone", status_code=201)
async def clone_structure(structure_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        s = await structures.clone(db, user, structure_id)
        await db.commit()
    return await _structure_dict(db, s)


@router.post("/programme-structures/{structure_id}/retire")
async def retire_structure(structure_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        s = await structures.retire(db, user, structure_id)
        await db.commit()
    return await _structure_dict(db, s)


@router.patch("/programme-terms/{term_id}")
async def rename_term(term_id: UUID, body: TermLabel, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        t = await structures.rename_term_label(db, user, term_id, body.label)
        await db.commit()
    return _term_dict(t)


# ── batches ─────────────────────────────────────────────────────────────────────────────────────────────────────────────

@router.get("/batches")
async def list_batches(programme_id: Optional[UUID] = None, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    q = select(Batch).order_by(Batch.programme_id, Batch.name)
    if programme_id:
        q = q.where(Batch.programme_id == programme_id)
    out = []
    for b in (await db.execute(q)).scalars().all():
        d = _batch_dict(b)
        d["students"] = (await db.execute(select(func.count()).select_from(StudentProfile).where(StudentProfile.batch_id == b.id))).scalar_one()
        out.append(d)
    return out


@router.post("/batches", status_code=201)
async def create_batch(body: BatchCreate, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        b = await batches.create_batch(db, user, body.programme_id, body.admission_calendar_id, body.name)
        await db.commit()
    return _batch_dict(b)


# ── students: assignment, progression ───────────────────────────────────────────────────────────────────────────────────

async def _student_row(db: AsyncSession, u: User, prof: Optional[StudentProfile], prog: Optional[StudentProgression], term: Optional[ProgrammeTerm], batch: Optional[Batch]) -> dict:
    return {
        "id": str(u.id), "name": u.full_name, "email": u.email, "roll": u.student_roll, "is_active": u.is_active,
        "ams_programme_id": str(u.program_id) if u.program_id else None,
        "profile": {"batch_id": str(prof.batch_id), "batch_name": batch.name if batch else None, "structure_id": str(prof.structure_id), "programme_id": str(prof.programme_id)} if prof else None,
        "current_term": {"id": str(term.id), "label": term.label, "sequence_no": term.sequence_no} if term else None,
    }


@router.get("/students")
async def list_students(
    q: Optional[str] = None, programme_id: Optional[UUID] = None, batch_id: Optional[UUID] = None, assigned: Optional[bool] = None,
    limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin),
):
    base = (select(User, StudentProfile, StudentProgression, ProgrammeTerm, Batch).select_from(User)
            .outerjoin(StudentProfile, StudentProfile.student_id == User.id)
            .outerjoin(Batch, Batch.id == StudentProfile.batch_id)
            .outerjoin(StudentProgression, (StudentProgression.student_id == User.id) & (StudentProgression.is_current.is_(True)))
            .outerjoin(ProgrammeTerm, ProgrammeTerm.id == StudentProgression.term_id)
            .where(student_user_clause()))
    if programme_id:
        base = base.where(or_(User.program_id == programme_id, StudentProfile.programme_id == programme_id))
    if batch_id:
        base = base.where(StudentProfile.batch_id == batch_id)
    if assigned is True:
        base = base.where(StudentProfile.student_id.is_not(None))
    if assigned is False:
        base = base.where(StudentProfile.student_id.is_(None))
    if q and q.strip():
        like = f"%{q.strip()}%"
        base = base.where(or_(User.email.ilike(like), User.first_name.ilike(like), User.last_name.ilike(like), User.student_roll.ilike(like)))
    total = (await db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
    rows = (await db.execute(base.order_by(User.student_roll, User.email).limit(limit).offset(offset))).all()
    return {"total": total, "items": [await _student_row(db, u, pf, pg, tm, bt) for u, pf, pg, tm, bt in rows]}


@router.get("/students/{student_id}")
async def student_detail(student_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    u = (await db.execute(select(User).where(User.id == student_id, student_user_clause()))).scalar_one_or_none()
    if not u:
        raise HTTPException(404, "Student not found.")
    prof = await db.get(StudentProfile, student_id)
    cur = await progression.get_current(db, student_id)
    term = await db.get(ProgrammeTerm, cur.term_id) if cur else None
    batch = await db.get(Batch, prof.batch_id) if prof else None
    hist = []
    for h in await progression.history(db, student_id):
        t = await db.get(ProgrammeTerm, h.term_id)
        hist.append({"id": str(h.id), "term": t.label if t else None, "sequence_no": t.sequence_no if t else None, "cause": h.cause, "state": h.state,
                     "is_current": h.is_current, "effective_from": _iso(h.effective_from), "effective_to": _iso(h.effective_to), "reason": h.reason,
                     "changed_by": str(h.changed_by) if h.changed_by else None, "admission_id": str(h.admission_id) if h.admission_id else None})
    adms = (await db.execute(select(SemesterAdmission).where(SemesterAdmission.student_id == student_id).order_by(SemesterAdmission.applied_at.desc()))).scalars().all()
    d = await _student_row(db, u, prof, cur, term, batch)
    d["progression_history"] = hist
    d["admissions"] = [{"id": str(a.id), "status": a.status, "window_id": str(a.window_id), "applied_at": _iso(a.applied_at)} for a in adms]
    return d


async def _preview_rows(db: AsyncSession, body: AssignBody) -> list[dict]:
    out = []
    for it in body.items:
        errs, objs = await batches.validate_assignment(db, it.student_id, body.batch_id, body.structure_id, body.term_id, body.ams_semester_id)
        s = objs.get("student")
        out.append({"student_id": str(it.student_id), "name": s.full_name if s else None, "roll": s.student_roll if s else None, "ok": not errs, "errors": errs})
    return out


@router.post("/students/assignments/preview")
async def preview_assignment(body: AssignBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Review step of the administrator-reviewed assignment: nothing is written."""
    rows = await _preview_rows(db, body)
    return {"ok_count": sum(r["ok"] for r in rows), "error_count": sum(not r["ok"] for r in rows), "rows": rows}


@router.post("/students/assignments/confirm")
async def confirm_assignment(body: AssignBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Applies the assignment per student (each row re-validated on the server; a bad row never blocks the others)."""
    results = []
    for it in body.items:
        try:
            async with sap_txn(db):
                async with db.begin_nested():
                    await batches.assign_student(db, user, it.student_id, body.batch_id, body.structure_id, body.term_id, body.reason, body.ams_semester_id)
                await db.commit()
            results.append({"student_id": str(it.student_id), "ok": True})
        except HTTPException as exc:
            await db.rollback()
            results.append({"student_id": str(it.student_id), "ok": False, "detail": exc.detail})
    return {"ok_count": sum(r["ok"] for r in results), "error_count": sum(not r["ok"] for r in results), "results": results}


@router.post("/students/{student_id}/progression/correct")
async def correct_progression(student_id: UUID, body: CorrectProgression, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """An individual correction of the student's current term (reason mandatory; history is preserved)."""
    async with sap_txn(db):
        row = await progression.change_progression(db, student_id=student_id, term_id=body.term_id, cause="correction", actor_id=user.id, reason=body.reason)
        await db.commit()
    return {"id": str(row.id), "term_id": str(row.term_id), "cause": row.cause}


# ── batch corrections (two-person) ──────────────────────────────────────────────────────────────────────────────────────

def _correction_dict(c: BatchCorrection) -> dict:
    return {"id": str(c.id), "student_id": str(c.student_id), "from_batch_id": str(c.from_batch_id), "to_batch_id": str(c.to_batch_id), "reason": c.reason,
            "status": c.status, "requested_by": str(c.requested_by), "requested_at": _iso(c.requested_at), "decided_by": str(c.decided_by) if c.decided_by else None,
            "decided_at": _iso(c.decided_at), "decision_remark": c.decision_remark}


@router.get("/batch-corrections")
async def list_corrections(status: Optional[str] = None, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    q = select(BatchCorrection).order_by(BatchCorrection.requested_at.desc())
    if status:
        q = q.where(BatchCorrection.status == status)
    return [_correction_dict(c) for c in (await db.execute(q)).scalars().all()]


@router.post("/batch-corrections", status_code=201)
async def request_correction(body: CorrectionCreate, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        c = await batches.request_correction(db, user, body.student_id, body.to_batch_id, body.reason)
        await db.commit()
    return _correction_dict(c)


@router.post("/batch-corrections/{correction_id}/approve")
async def approve_correction(correction_id: UUID, body: Decision, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        c = await batches.decide_correction(db, user, correction_id, True, body.remark)
        await db.commit()
    return _correction_dict(c)


@router.post("/batch-corrections/{correction_id}/reject")
async def reject_correction(correction_id: UUID, body: Decision, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        c = await batches.decide_correction(db, user, correction_id, False, body.remark)
        await db.commit()
    return _correction_dict(c)
