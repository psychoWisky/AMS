"""UG internship at the Veterinary Clinical Complex and the FINAL consolidated UG result (docs/UG_MODERATION_COLLEGE_INTERNSHIP_IMPLEMENTATION_PLAN.md, switch
UG_INTERNSHIP_ENABLED).

    CoE forwards the eligible batch to the VCC Director -> the Director records S / US per student and submits -> CoE compiles and publishes the final result.

Eligibility = every UG academic obligation cleared (`app.core.ug.academic_complete`: years 1-4 passed, no P / F / AB / ordinary non-credit US / NCC outstanding, 4th
Professional result published). A US means ONE additional internship year (attempt 2). A US in attempt 2 leaves the student `internship_unresolved` pending an AVFU
decision: no further attempt is ever created (database CHECK attempt_no IN (1, 2)), and the student is shown neither complete nor failed. The internship is not a course:
it never touches the GPA / CGPA, and the professional-year results stay separate."""
from datetime import datetime, timezone
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import ug, ug_rules
from app.core.config import settings
from app.core.dependencies import get_current_user, require_roles, student_user_clause
from app.db.base import get_db
from app.models.academic import AcademicCalendar
from app.models.ug import (YEAR_LABELS, UgFinalResult, UgInternshipBatch, UgInternshipRecord, UgInternshipRecordVersion, UgYearResult)
from app.models.user import Program, User, UserRole, UserRoleAssignment

router = APIRouter(prefix="/ug/internship", tags=["UG Internship"])

_COE = UserRole.CONTROLLER_OF_EXAMINATION
_STAFF = (UserRole.SUPER_ADMIN, _COE)
STATUS_LABELS = {"completed": "Internship completed (Satisfactory)", "repeat_internship": "Unsatisfactory - one additional internship year",
                 "internship_unresolved": "Unsatisfactory in the additional internship year - pending AVFU decision"}


def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt else None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _enabled() -> None:
    if not settings.UG_INTERNSHIP_ENABLED:
        raise HTTPException(409, "The UG internship module is not enabled.")


@router.get("/status")
async def internship_status(user: User = Depends(get_current_user)):
    return {"enabled": settings.UG_INTERNSHIP_ENABLED}


async def _records(db: AsyncSession, student_ids: list) -> dict:
    """student_id -> [(record, batch)] ordered by attempt."""
    out: dict = {}
    if not student_ids:
        return out
    for r, b in (await db.execute(select(UgInternshipRecord, UgInternshipBatch).join(UgInternshipBatch, UgInternshipBatch.id == UgInternshipRecord.batch_id)
                                  .where(UgInternshipRecord.student_id.in_(student_ids)).order_by(UgInternshipRecord.attempt_no))).all():
        out.setdefault(r.student_id, []).append((r, b))
    return out


def internship_state(recs: list) -> str:
    """none / in_progress / completed / repeat_internship (eligible for attempt 2) / internship_unresolved. Only PUBLISHED results count."""
    if not recs:
        return "none"
    r, b = recs[-1]
    if b.status != "published" or r.result is None:
        return "in_progress"
    if r.result == "S":
        return "completed"
    return "repeat_internship" if r.attempt_no == 1 else "internship_unresolved"


async def _candidates(db: AsyncSession, program_id: UUID) -> list:
    students = (await db.execute(select(User).where(User.program_id == program_id, User.is_active == True, student_user_clause()).order_by(User.student_roll))).scalars().all()  # noqa: E712
    recs = await _records(db, [s.id for s in students])
    out = []
    for s in students:
        st = internship_state(recs.get(s.id, []))
        if st == "none":
            ok, reasons = await ug.academic_complete(db, s.id)
            out.append({"student_id": str(s.id), "name": s.full_name, "roll": s.student_roll, "state": st, "eligible": ok, "attempt_no": 1, "reasons": reasons})
        else:
            out.append({"student_id": str(s.id), "name": s.full_name, "roll": s.student_roll, "state": st, "eligible": st == "repeat_internship",
                        "attempt_no": 2 if st == "repeat_internship" else None,
                        "reasons": [] if st == "repeat_internship" else [STATUS_LABELS.get(st, "internship in progress")]})
    return out


@router.get("/eligible")
async def eligible(program_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_STAFF))):
    _enabled()
    p = await db.get(Program, program_id)
    if not p or p.level != "UG":
        raise HTTPException(404, "UG programme not found.")
    return await _candidates(db, program_id)


class BatchIn(BaseModel):
    program_id: UUID
    calendar_id: UUID
    title: Optional[str] = None
    student_ids: Optional[List[UUID]] = None


async def _add_records(db: AsyncSession, batch: UgInternshipBatch, student_ids: Optional[list]) -> int:
    cands = {c["student_id"]: c for c in await _candidates(db, batch.program_id) if c["eligible"]}
    wanted = [str(s) for s in student_ids] if student_ids is not None else list(cands)
    bad = [s for s in wanted if s not in cands]
    if bad:
        raise HTTPException(400, f"{len(bad)} selected student(s) are not eligible for the internship (every academic obligation, including NCC, must be cleared).")
    if not wanted:
        return 0
    t = UgInternshipRecord.__table__
    import uuid as _uuid
    rows = [{"id": _uuid.uuid4(), "batch_id": batch.id, "student_id": UUID(s), "attempt_no": cands[s]["attempt_no"]} for s in wanted]
    created = (await db.execute(pg_insert(t).values(rows).on_conflict_do_nothing().returning(t.c.student_id))).all()   # no duplicate attempt, ever
    return len(created)


async def _vcc_ids(db: AsyncSession) -> list:
    return list((await db.execute(select(UserRoleAssignment.user_id).where(UserRoleAssignment.role == UserRole.VCC_DIRECTOR))).scalars().all())


@router.post("/batches", status_code=201)
async def forward_batch(body: BatchIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    """CoE: forward the eligible students of a UG programme to the VCC Director (one internship record each; attempt 2 for a student repeating after a US)."""
    _enabled()
    p = await db.get(Program, body.program_id)
    if not p or p.level != "UG":
        raise HTTPException(404, "UG programme not found.")
    if not await db.get(AcademicCalendar, body.calendar_id):
        raise HTTPException(404, "Academic year not found.")
    b = UgInternshipBatch(program_id=p.id, calendar_id=body.calendar_id, title=(body.title or "").strip() or None, status="with_vcc", forwarded_by=user.id, forwarded_at=_now())
    db.add(b)
    await db.flush()
    n = await _add_records(db, b, body.student_ids)
    if not n:
        raise HTTPException(400, "No eligible student to forward (or every eligible student is already in an internship batch).")
    ug.audit(db, user, "ug.internship.forward", "ug_internship_batch", b.id, {"program_id": str(p.id), "calendar_id": str(body.calendar_id), "students": n})
    for uid in await _vcc_ids(db):
        ug.notify(db, uid, "Internship batch forwarded", f"{p.name}: {n} intern(s) await your Satisfactory / Unsatisfactory result.", "ug_internship_batch", b.id)
    await db.commit()
    return {"id": str(b.id), "students": n}


class AddIn(BaseModel):
    student_ids: Optional[List[UUID]] = None


@router.post("/batches/{batch_id}/students")
async def add_students(batch_id: UUID, body: AddIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    """Re-forward: add late eligible students to a batch still with the Director (idempotent: nobody is added twice)."""
    _enabled()
    b = await _batch(db, batch_id, user, lock=True)
    if b.status != "with_vcc":
        raise HTTPException(409, "Students can be added only while the batch is with the VCC Director.")
    n = await _add_records(db, b, body.student_ids)
    ug.audit(db, user, "ug.internship.add_students", "ug_internship_batch", b.id, {"added": n})
    await db.commit()
    return {"added": n}


async def _batch(db: AsyncSession, batch_id: UUID, user: User, *, lock: bool = False) -> UgInternshipBatch:
    q = select(UgInternshipBatch).where(UgInternshipBatch.id == batch_id)
    b = (await db.execute(q.with_for_update() if lock else q)).scalar_one_or_none()
    if not b or user.active_role not in (*_STAFF, UserRole.VCC_DIRECTOR):
        raise HTTPException(404, "Internship batch not found.")
    return b


async def _batch_dict(db: AsyncSession, b: UgInternshipBatch, *, records: bool) -> dict:
    p, cal = await db.get(Program, b.program_id), await db.get(AcademicCalendar, b.calendar_id)
    n = (await db.execute(select(func.count()).select_from(UgInternshipRecord).where(UgInternshipRecord.batch_id == b.id))).scalar_one()
    d = {"id": str(b.id), "program_id": str(b.program_id), "program": p.name if p else None, "academic_year": cal.academic_year if cal else None, "title": b.title,
         "status": b.status, "version": b.version, "students": n, "forwarded_at": _iso(b.forwarded_at), "submitted_at": _iso(b.submitted_at),
         "returned_remark": b.returned_remark, "compiled_at": _iso(b.compiled_at), "published_at": _iso(b.published_at)}
    if records:
        rows = (await db.execute(select(UgInternshipRecord, User).join(User, User.id == UgInternshipRecord.student_id).where(UgInternshipRecord.batch_id == b.id)
                                 .order_by(User.student_roll, User.first_name))).all()
        finals = {f.record_id: f for f in (await db.execute(select(UgFinalResult).where(UgFinalResult.batch_id == b.id))).scalars().all()}
        d["records"] = [{"id": str(r.id), "student_id": str(u.id), "name": u.full_name, "roll": u.student_roll, "attempt_no": r.attempt_no, "result": r.result, "remark": r.remark,
                         "entered_at": _iso(r.entered_at), "final": {"status": finals[r.id].status, "internship_status": finals[r.id].internship_status} if r.id in finals else None}
                        for r, u in rows]
    return d


@router.get("/batches")
async def list_batches(db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_STAFF, UserRole.VCC_DIRECTOR))):
    _enabled()
    rows = (await db.execute(select(UgInternshipBatch).order_by(UgInternshipBatch.created_at.desc()))).scalars().all()
    return [await _batch_dict(db, b, records=False) for b in rows]


@router.get("/batches/{batch_id}")
async def batch_detail(batch_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    _enabled()
    return await _batch_dict(db, await _batch(db, batch_id, user), records=True)


class ResultItem(BaseModel):
    student_id: UUID
    result: Optional[str] = None
    remark: Optional[str] = None


class ResultsIn(BaseModel):
    entries: List[ResultItem]


@router.put("/batches/{batch_id}/results")
async def enter_results(batch_id: UUID, body: ResultsIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.VCC_DIRECTOR))):
    """VCC Director: record S (Satisfactory) / US (Unsatisfactory) per intern (drafts allowed) while the batch is with the Director."""
    _enabled()
    b = await _batch(db, batch_id, user, lock=True)
    if b.status != "with_vcc":
        raise HTTPException(409, "This batch is not with the VCC Director.")
    recs = {r.student_id: r for r in (await db.execute(select(UgInternshipRecord).where(UgInternshipRecord.batch_id == b.id))).scalars().all()}
    for it in body.entries:
        if it.student_id not in recs:
            raise HTTPException(400, "A submitted student is not part of this batch.")
        if it.result not in (None, "S", "US"):
            raise HTTPException(422, "The internship result must be S (Satisfactory) or US (Unsatisfactory).")
    for it in body.entries:
        r = recs[it.student_id]
        r.result, r.remark, r.entered_by, r.entered_at = it.result, (it.remark or "").strip() or None, user.id, _now()
    ug.audit(db, user, "ug.internship.results_saved", "ug_internship_batch", b.id, {"entries": [{"student_id": str(i.student_id), "result": i.result} for i in body.entries]})
    await db.commit()
    return {"message": "Saved."}


@router.post("/batches/{batch_id}/submit")
async def submit_batch(batch_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.VCC_DIRECTOR))):
    _enabled()
    b = await _batch(db, batch_id, user, lock=True)
    if b.status != "with_vcc":
        raise HTTPException(409, "This batch is not with the VCC Director.")
    missing = (await db.execute(select(func.count()).select_from(UgInternshipRecord).where(UgInternshipRecord.batch_id == b.id, UgInternshipRecord.result.is_(None)))).scalar_one()
    if missing:
        raise HTTPException(409, f"Enter S or US for every intern before submitting ({missing} missing).")
    b.status, b.submitted_by, b.submitted_at = "submitted", user.id, _now()
    ug.audit(db, user, "ug.internship.submit", "ug_internship_batch", b.id, {})
    for uid in (await db.execute(select(UserRoleAssignment.user_id).where(UserRoleAssignment.role == _COE))).scalars().all():
        ug.notify(db, uid, "Internship results submitted", "The VCC Director submitted an internship batch: compile and publish the final result.", "ug_internship_batch", b.id)
    await db.commit()
    return {"status": b.status}


class RemarkIn(BaseModel):
    remark: str


@router.post("/batches/{batch_id}/return")
async def return_batch(batch_id: UUID, body: RemarkIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    _enabled()
    b = await _batch(db, batch_id, user, lock=True)
    if b.status != "submitted" or not body.remark.strip():
        raise HTTPException(409 if b.status != "submitted" else 422, "Only a submitted batch can be returned, with a remark.")
    b.status, b.returned_remark = "with_vcc", body.remark.strip()
    ug.audit(db, user, "ug.internship.return", "ug_internship_batch", b.id, {"remark": b.returned_remark})
    for uid in await _vcc_ids(db):
        ug.notify(db, uid, "Internship batch returned", b.returned_remark, "ug_internship_batch", b.id)
    await db.commit()
    return {"status": b.status}


async def _year_snapshot(db: AsyncSession, student_id: UUID) -> tuple:
    rows = (await db.execute(select(UgYearResult).where(UgYearResult.student_id == student_id, UgYearResult.status == "published")
                             .order_by(UgYearResult.professional_year, UgYearResult.published_at))).scalars().all()
    latest = {r.professional_year: r for r in rows}
    years = [{"professional_year": y, "label": YEAR_LABELS[y], "result_id": str(r.id), "academic_year": r.academic_year, "outcome": r.outcome,
              "gpa": None if r.gpa is None else ug_rules.show3(r.gpa)} for y, r in sorted(latest.items())]
    cgpa = ug_rules.cgpa([r.gpa for _, r in sorted(latest.items()) if r.gpa is not None])
    return years, cgpa


@router.post("/batches/{batch_id}/compile")
async def compile_batch(batch_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    """CoE: compile the FINAL consolidated result of each intern (published professional-year results + the internship outcome). The year results are referenced, never
    changed; the internship never enters the GPA / CGPA."""
    _enabled()
    b = await _batch(db, batch_id, user, lock=True)
    if b.status not in ("submitted", "compiled"):
        raise HTTPException(409, "Only a submitted batch can be compiled.")
    recs = (await db.execute(select(UgInternshipRecord).where(UgInternshipRecord.batch_id == b.id))).scalars().all()
    finals = {f.record_id: f for f in (await db.execute(select(UgFinalResult).where(UgFinalResult.batch_id == b.id))).scalars().all()}
    now = _now()
    for r in recs:
        st = "completed" if r.result == "S" else ("repeat_internship" if r.attempt_no == 1 else "internship_unresolved")
        years, cgpa = await _year_snapshot(db, r.student_id)
        snap = {"years": years, "internship": {"attempt_no": r.attempt_no, "result": r.result, "status": st, "label": STATUS_LABELS[st], "batch_version": b.version}}
        f = finals.get(r.id) or UgFinalResult(student_id=r.student_id, batch_id=b.id, record_id=r.id, internship_status=st)
        f.internship_status, f.cgpa, f.snapshot, f.status, f.compiled_by, f.compiled_at, f.published_at, f.published_by = st, cgpa, snap, "compiled", user.id, now, None, None
        db.add(f)
    b.status, b.compiled_by, b.compiled_at = "compiled", user.id, now
    ug.audit(db, user, "ug.internship.compile", "ug_internship_batch", b.id, {"records": len(recs), "version": b.version})
    await db.commit()
    return {"status": b.status, "compiled": len(recs)}


@router.post("/batches/{batch_id}/publish")
async def publish_batch(batch_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    _enabled()
    b = await _batch(db, batch_id, user, lock=True)
    if b.status != "compiled":
        raise HTTPException(409, "Compile the batch before publishing it.")
    now = _now()
    finals = (await db.execute(select(UgFinalResult).where(UgFinalResult.batch_id == b.id))).scalars().all()
    for f in finals:
        f.status, f.published_by, f.published_at = "published", user.id, now
        ug.notify(db, f.student_id, "Final result published", STATUS_LABELS[f.internship_status], "ug_final_result", f.id)
    b.status, b.published_by, b.published_at = "published", user.id, now
    ug.audit(db, user, "ug.internship.publish", "ug_internship_batch", b.id, {"final_results": len(finals), "version": b.version,
             "unresolved": [str(f.student_id) for f in finals if f.internship_status == "internship_unresolved"]})
    await db.commit()
    return {"status": b.status, "published": len(finals)}


@router.post("/batches/{batch_id}/reopen")
async def reopen_batch(batch_id: UUID, body: RemarkIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    """CoE: re-open a PUBLISHED batch for a correction by the Director. Every current result is kept as a version (nothing overwritten without a trace); the batch's
    version is bumped and the final results become unpublished until re-published."""
    _enabled()
    b = await _batch(db, batch_id, user, lock=True)
    if b.status != "published" or not body.remark.strip():
        raise HTTPException(409 if b.status != "published" else 422, "Only a published batch can be re-opened, with a remark.")
    for r in (await db.execute(select(UgInternshipRecord).where(UgInternshipRecord.batch_id == b.id))).scalars().all():
        db.add(UgInternshipRecordVersion(record_id=r.id, batch_version=b.version, result=r.result, remark=r.remark, entered_by=r.entered_by, entered_at=r.entered_at))
    for f in (await db.execute(select(UgFinalResult).where(UgFinalResult.batch_id == b.id))).scalars().all():
        f.status, f.published_at, f.published_by = "compiled", None, None
    b.version, b.status, b.returned_remark = b.version + 1, "with_vcc", body.remark.strip()
    ug.audit(db, user, "ug.internship.reopen", "ug_internship_batch", b.id, {"remark": b.returned_remark, "version": b.version})
    await db.commit()
    return {"status": b.status, "version": b.version}


@router.get("/mine")
async def my_final_result(db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.STUDENT))):
    """The student's PUBLISHED final consolidated result(s) (latest last). Professional-year results remain available separately at /ug/results/mine."""
    if not settings.UG_INTERNSHIP_ENABLED:
        return []
    rows = (await db.execute(select(UgFinalResult).where(UgFinalResult.student_id == user.id, UgFinalResult.status == "published").order_by(UgFinalResult.published_at))).scalars().all()
    return [{"id": str(f.id), "internship_status": f.internship_status, "label": STATUS_LABELS[f.internship_status], "cgpa": None if f.cgpa is None else ug_rules.show3(f.cgpa),
             "published_at": _iso(f.published_at), **f.snapshot} for f in rows]
