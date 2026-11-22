"""Admission windows (explicitly opened/closed by a SAP administrator) and the administrator's explicit eligibility decisions.

Closing a window only prevents NEW applications: existing admissions, clearance cases, payments and financial records are untouched.
The candidate list is a REVIEW AID: it shows each batch student's current term, the target term and objective blockers. It does not
decide eligibility, and it applies no academic rule (which students may be admitted to a term is AVFU's open decision D-1/D-13) —
the administrator confirms each student explicitly."""
from fastapi import HTTPException
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.sap.common import need_remark, now
from app.core.sap.sap_audit import audit
from app.models.academic import AcademicCalendar
from app.models.sap import (
    AdmissionEligibility, AdmissionWindow, Batch, ProgrammeStructure, ProgrammeTerm, SemesterAdmission, StudentProfile, StudentProgression,
)
from app.models.user import College, CollegeProgram, Program, User


async def get(db: AsyncSession, window_id, *, lock: bool = False) -> AdmissionWindow:
    q = select(AdmissionWindow).where(AdmissionWindow.id == window_id)
    if lock:
        q = q.with_for_update()
    w = (await db.execute(q)).scalar_one_or_none()
    if not w:
        raise HTTPException(404, "Admission window not found.")
    return w


async def create_window(db: AsyncSession, actor, *, name: str, college_id, programme_id, calendar_id, batch_id, target_term_id) -> AdmissionWindow:
    name = (name or "").strip()
    if not name:
        raise HTTPException(422, "A window name is required.")
    if not await db.get(College, college_id):
        raise HTTPException(404, "College not found.")
    prog = await db.get(Program, programme_id)
    if not prog or not prog.is_active:
        raise HTTPException(404, "Active programme not found.")
    if not (await db.execute(select(CollegeProgram.id).where(CollegeProgram.college_id == college_id, CollegeProgram.program_id == programme_id))).first():
        raise HTTPException(422, "That programme is not offered by that college.")
    if not await db.get(AcademicCalendar, calendar_id):
        raise HTTPException(404, "Academic calendar not found.")
    batch = await db.get(Batch, batch_id)
    if not batch or batch.programme_id != programme_id:
        raise HTTPException(422, "The batch does not belong to that programme.")
    term = await db.get(ProgrammeTerm, target_term_id)
    structure = await db.get(ProgrammeStructure, term.structure_id) if term else None
    if not structure or structure.programme_id != programme_id or structure.status != "active":
        raise HTTPException(422, "The target term must belong to an active structure of that programme.")
    w = AdmissionWindow(name=name, college_id=college_id, programme_id=programme_id, calendar_id=calendar_id, batch_id=batch_id,
                        target_term_id=target_term_id, status="draft", created_by=actor.id)
    db.add(w)
    await db.flush()
    audit(db, actor, "window.create", "admission_window", w.id, new={"name": name, "programme_id": programme_id, "batch_id": batch_id, "target_term_id": target_term_id})
    return w


async def open_window(db: AsyncSession, actor, window_id) -> AdmissionWindow:
    w = await get(db, window_id, lock=True)
    if w.status == "open":
        raise HTTPException(409, "The window is already open.")
    old = w.status
    w.status, w.opened_by, w.opened_at, w.closed_by, w.closed_at = "open", actor.id, now(), None, None
    await db.flush()
    audit(db, actor, "window.open", "admission_window", w.id, old={"status": old}, new={"status": "open"})
    return w


async def close_window(db: AsyncSession, actor, window_id) -> AdmissionWindow:
    w = await get(db, window_id, lock=True)
    if w.status != "open":
        raise HTTPException(409, "Only an open window can be closed.")
    w.status, w.closed_by, w.closed_at = "closed", actor.id, now()
    await db.flush()
    audit(db, actor, "window.close", "admission_window", w.id, old={"status": "open"}, new={"status": "closed"})
    return w


async def candidates(db: AsyncSession, window_id) -> list[dict]:
    w = await get(db, window_id)
    target = await db.get(ProgrammeTerm, w.target_term_id)
    rows = (await db.execute(
        select(User, StudentProfile, StudentProgression, ProgrammeTerm)
        .join(StudentProfile, StudentProfile.student_id == User.id)
        .outerjoin(StudentProgression, and_(StudentProgression.student_id == User.id, StudentProgression.is_current.is_(True)))
        .outerjoin(ProgrammeTerm, ProgrammeTerm.id == StudentProgression.term_id)
        .where(StudentProfile.batch_id == w.batch_id).order_by(User.student_roll)
    )).all()
    adm = {a.student_id: a for a in (await db.execute(select(SemesterAdmission).where(SemesterAdmission.window_id == w.id))).scalars().all()}
    elig = {e.student_id: e for e in (await db.execute(select(AdmissionEligibility).where(AdmissionEligibility.window_id == w.id))).scalars().all()}
    out = []
    for u, pf, prog, term in rows:
        blocks, warns = [], []
        if not u.is_active:
            blocks.append("inactive")
        if u.program_id != w.programme_id:
            blocks.append("programme_mismatch")
        if target is not None and pf.structure_id != target.structure_id:
            blocks.append("structure_mismatch")          # the student follows another structure version than the target term belongs to
        if prog is None:
            blocks.append("no_current_position")
        elif term is not None and target is not None and term.sequence_no >= target.sequence_no:
            warns.append("target_term_not_after_current_term")
        e, a = elig.get(u.id), adm.get(u.id)
        out.append({
            "student_id": str(u.id), "name": u.full_name, "roll": u.student_roll, "email": u.email,
            "current_term": {"id": str(term.id), "label": term.label, "sequence_no": term.sequence_no} if term else None,
            "target_term": {"id": str(target.id), "label": target.label, "sequence_no": target.sequence_no} if target else None,
            "blocks": blocks, "warnings": warns,
            "eligibility": {"state": e.state, "reason": e.reason} if e else None,
            "admission_status": a.status if a else None,
        })
    return out


async def set_eligibility(db: AsyncSession, actor, window_id, decisions: list[dict]) -> list[dict]:
    """Confirm or withhold eligibility per student (per-row savepoints, per-row results). An `eligible` decision is refused for objective
    blockers; `ineligible` needs a reason; nothing changes once the student has applied or the window is closed."""
    w = await get(db, window_id, lock=True)
    if w.status == "closed":
        raise HTTPException(409, "The window is closed; eligibility can no longer be changed.")
    results = []
    for d in decisions:
        sid, state, reason = d["student_id"], d["state"], (d.get("reason") or "").strip() or None
        try:
            async with db.begin_nested():
                if state not in ("eligible", "ineligible"):
                    raise HTTPException(422, "State must be 'eligible' or 'ineligible'.")
                if state == "ineligible" and not reason:
                    raise HTTPException(422, "A reason is required to mark a student ineligible.")
                profile = await db.get(StudentProfile, sid)
                if not profile or profile.batch_id != w.batch_id:
                    raise HTTPException(422, "The student is not in this window's batch.")
                student = await db.get(User, sid)
                if state == "eligible":
                    if not student or not student.is_active:
                        raise HTTPException(422, "The student account is inactive.")
                    if student.program_id != w.programme_id:
                        raise HTTPException(422, "The student's AMS programme differs from the window's programme.")
                    target = await db.get(ProgrammeTerm, w.target_term_id)
                    if target is None or profile.structure_id != target.structure_id:
                        raise HTTPException(422, "The student follows a different programme-structure version than the window's target term belongs to.")
                    if await db.scalar(select(StudentProgression.id).where(StudentProgression.student_id == sid, StudentProgression.is_current.is_(True))) is None:
                        raise HTTPException(422, "The student has no current SAP position.")
                if await db.scalar(select(SemesterAdmission.id).where(SemesterAdmission.window_id == w.id, SemesterAdmission.student_id == sid)):
                    raise HTTPException(409, "The student has already applied; their eligibility can no longer change.")
                e = (await db.execute(select(AdmissionEligibility).where(AdmissionEligibility.window_id == w.id, AdmissionEligibility.student_id == sid).with_for_update())).scalar_one_or_none()
                old = e.state if e else None
                if e:
                    e.state, e.reason, e.decided_by, e.decided_at = state, reason, actor.id, now()
                else:
                    e = AdmissionEligibility(window_id=w.id, student_id=sid, state=state, reason=reason, decided_by=actor.id)
                    db.add(e)
                await db.flush()
                audit(db, actor, "eligibility.set", "admission_eligibility", e.id, old={"state": old}, new={"state": state, "student_id": sid, "window_id": w.id}, meta={"reason": reason})
            results.append({"student_id": str(sid), "ok": True, "state": state})
        except HTTPException as exc:
            results.append({"student_id": str(sid), "ok": False, "detail": exc.detail})
    return results
