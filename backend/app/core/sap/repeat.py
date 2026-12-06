"""Repeat-student placement (AMS-SAP integration). A Master's / PhD student who exceeded the F-grade limit repeats the SAME semester with a later batch.

The student's own batch (`StudentProfile.batch_id`) is NEVER changed - their original identity, history and results stay as they are. A SAP administrator PLACES the student:
a `RepeatPlacement` records the original batch, the repeated term, the failed AMS semester, the target (later) batch and, once that batch has a window for the term, the
window. While the placement is `placed` the student may take part in that window (eligibility, application, the database admission guard) and nowhere else. Confirming the
admission appends a progression row for the SAME term with cause `repeat_admission`, marks the placement `readmitted` and records the AMS semester of the new attempt - which
is what makes the repeated semester's grades (not the failed attempt's) count for CGPA.

Do not confuse this with the Repeat GRADESHEET type, which is a re-examination.

Which batch is "next" has no AVFU rule: `suggest_batches` PROPOSES the earlier-admitted-first candidates and the administrator decides."""
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.academic_standing import REPEAT, compute_standing, in_scope, programme_level
from app.core.sap import progression
from app.core.sap.common import need_remark, now
from app.core.sap.sap_audit import audit
from app.models.academic import AcademicCalendar, Semester
from app.models.sap import (
    AdmissionStandingCheck, AdmissionWindow, Batch, ProgrammeTerm, RepeatPlacement, SemesterAdmission, StudentProfile, StudentProgression,
)
from app.models.user import Program, User


NOT_NEXT_TERM = "The target term is not the term immediately after the student's current term; a student can not skip an academic term."


def is_exact_next(cur_term, target) -> bool:
    """Normal (non-repeat) admission moves a student exactly ONE term forward. Same-semester readmission of a placed repeat student is the only other path
    and is validated separately (target == current term)."""
    return cur_term is not None and target is not None and target.sequence_no == cur_term.sequence_no + 1


async def active_for_student(db: AsyncSession, student_id) -> Optional[RepeatPlacement]:
    return (await db.execute(select(RepeatPlacement).where(RepeatPlacement.student_id == student_id, RepeatPlacement.status == "placed"))).scalar_one_or_none()


async def active_for_window(db: AsyncSession, student_id, window_id) -> Optional[RepeatPlacement]:
    return (await db.execute(select(RepeatPlacement).where(RepeatPlacement.student_id == student_id, RepeatPlacement.window_id == window_id,
                                                           RepeatPlacement.status == "placed"))).scalar_one_or_none()


async def in_window_cohort(db: AsyncSession, profile: Optional[StudentProfile], window: AdmissionWindow) -> bool:
    """The student belongs to the window's batch, or is a repeat student placed into this very window."""
    if profile is None:
        return False
    return profile.batch_id == window.batch_id or await active_for_window(db, profile.student_id, window.id) is not None


async def link_window(db: AsyncSession, window: AdmissionWindow) -> int:
    """Attach a newly created window to the placements waiting for that batch + term. Returns how many were linked."""
    res = await db.execute(update(RepeatPlacement).where(
        RepeatPlacement.status == "placed", RepeatPlacement.window_id.is_(None), RepeatPlacement.target_batch_id == window.batch_id,
        RepeatPlacement.repeat_term_id == window.target_term_id).values(window_id=window.id))
    return res.rowcount or 0


async def suggest_batches(db: AsyncSession, profile: StudentProfile, repeat_term_id) -> list[dict]:
    """Candidate target batches: same programme, ACTIVE, admitted in a LATER academic year than the student's own batch, earliest first. A suggestion, never a decision."""
    own = await db.get(Batch, profile.batch_id)
    own_cal = await db.get(AcademicCalendar, own.admission_calendar_id)
    rows = (await db.execute(
        select(Batch, AcademicCalendar).join(AcademicCalendar, AcademicCalendar.id == Batch.admission_calendar_id)
        .where(Batch.programme_id == own.programme_id, Batch.status == "active", Batch.id != own.id, AcademicCalendar.start_date > own_cal.start_date)
        .order_by(AcademicCalendar.start_date))).all()
    out = []
    for b, cal in rows:
        w = (await db.execute(select(AdmissionWindow).where(AdmissionWindow.batch_id == b.id, AdmissionWindow.target_term_id == repeat_term_id)
                              .order_by(AdmissionWindow.created_at.desc()).limit(1))).scalar_one_or_none()
        out.append({"batch_id": str(b.id), "name": b.name, "academic_year": cal.academic_year,
                    "window": {"id": str(w.id), "status": w.status, "name": w.name} if w else None})
    return out


async def _snapshot(db: AsyncSession, actor, student_id, standing) -> AdmissionStandingCheck:
    chk = AdmissionStandingCheck(
        student_id=student_id, window_id=None, stage="placement", basis="standing", state=standing.state, allowed=False, enforced=True, reason=standing.reason,
        f_count=standing.f_count, f_limit=standing.limit, term_sequence_no=standing.term_sequence_no, ams_semester_id=standing.ams_semester_id, result_id=standing.result_id,
        result_version_id=standing.result_version_id, result_version=standing.result_version, withheld=standing.withheld, checked_by=getattr(actor, "id", None))
    db.add(chk)
    await db.flush()
    return chk


async def place(db: AsyncSession, actor, student_id, target_batch_id, remark: Optional[str]) -> RepeatPlacement:
    remark = need_remark(remark, "A remark")
    profile = await db.get(StudentProfile, student_id)
    if profile is None:
        raise HTTPException(404, "The student has no SAP profile.")
    level = await programme_level(db, student_id)
    if not in_scope(level):
        raise HTTPException(422, "Repeat placement applies to Master's and PhD students only.")
    cur = await progression.get_current(db, student_id, lock=True)
    if cur is None:
        raise HTTPException(409, "The student has no current SAP position.")
    if cur.ams_semester_id is None:
        raise HTTPException(409, "Map the student's AMS semester first (SAP admin -> AMS semester mapping): the academic standing can not be established without it.")
    if await active_for_student(db, student_id):
        raise HTTPException(409, "The student already has an active repeat placement.")
    term = await db.get(ProgrammeTerm, cur.term_id)
    standing = await compute_standing(db, student_id, cur.ams_semester_id, term.sequence_no if term else None, level=level)
    if standing.state != REPEAT:
        raise HTTPException(409, f"The student's academic standing is '{standing.state}', not 'repeat': only a student who exceeded the F-grade limit can be placed to repeat the semester.")
    target = await db.get(Batch, target_batch_id)
    own = await db.get(Batch, profile.batch_id)
    if target is None or own is None or target.programme_id != own.programme_id:
        raise HTTPException(422, "The target batch must belong to the student's programme.")
    if target.id == own.id:
        raise HTTPException(422, "The target batch must be a different batch from the student's own batch.")
    if target.status != "active":
        raise HTTPException(422, "The target batch is closed.")
    own_cal, tgt_cal = await db.get(AcademicCalendar, own.admission_calendar_id), await db.get(AcademicCalendar, target.admission_calendar_id)
    if tgt_cal.start_date <= own_cal.start_date:
        raise HTTPException(422, "The target batch must have been admitted in a LATER academic year than the student's own batch.")
    chk = await _snapshot(db, actor, student_id, standing)
    win = (await db.execute(select(AdmissionWindow).where(AdmissionWindow.batch_id == target.id, AdmissionWindow.target_term_id == term.id)
                            .order_by(AdmissionWindow.created_at.desc()).limit(1))).scalar_one_or_none()
    p = RepeatPlacement(student_id=student_id, original_batch_id=own.id, repeat_term_id=term.id, failed_ams_semester_id=cur.ams_semester_id, standing_check_id=chk.id,
                        target_batch_id=target.id, window_id=win.id if win else None, status="placed", remark=remark, placed_by=actor.id)
    db.add(p)
    await db.flush()
    audit(db, actor, "repeat.place", "repeat_placement", p.id, new={"student_id": student_id, "term_id": term.id, "target_batch_id": target.id, "window_id": win.id if win else None},
          meta={"remark": remark, "f_count": standing.f_count, "limit": standing.limit, "result_version": standing.result_version})
    return p


async def cancel(db: AsyncSession, actor, placement_id, remark: Optional[str]) -> RepeatPlacement:
    remark = need_remark(remark, "A remark")
    p = (await db.execute(select(RepeatPlacement).where(RepeatPlacement.id == placement_id).with_for_update())).scalar_one_or_none()
    if p is None:
        raise HTTPException(404, "Placement not found.")
    if p.status != "placed":
        raise HTTPException(409, f"The placement is already {p.status}.")
    if p.window_id is not None:
        open_adm = await db.scalar(select(SemesterAdmission.id).where(SemesterAdmission.student_id == p.student_id, SemesterAdmission.window_id == p.window_id,
                                                                      SemesterAdmission.status.notin_(("rejected", "cancelled"))))
        if open_adm:
            raise HTTPException(409, "The student has an admission in the target window; reject or cancel it before cancelling the placement.")
    p.status, p.cancelled_by, p.cancelled_at, p.cancel_remark = "cancelled", actor.id, now(), remark
    await db.flush()
    audit(db, actor, "repeat.cancel", "repeat_placement", p.id, new={"status": "cancelled"}, meta={"remark": remark})
    return p


async def mark_readmitted(db: AsyncSession, placement: RepeatPlacement, admission: SemesterAdmission, window: AdmissionWindow, actor) -> None:
    placement.status, placement.admission_id, placement.readmission_ams_semester_id, placement.readmitted_at = "readmitted", admission.id, window.ams_semester_id, now()
    await db.flush()
    audit(db, actor, "repeat.readmitted", "repeat_placement", placement.id, new={"status": "readmitted", "admission_id": admission.id, "ams_semester_id": window.ams_semester_id})


def _placement_dict(p: RepeatPlacement, extra: Optional[dict] = None) -> dict:
    d = {"id": str(p.id), "student_id": str(p.student_id), "status": p.status, "remark": p.remark, "placed_at": p.placed_at.isoformat() if p.placed_at else None,
         "original_batch_id": str(p.original_batch_id), "target_batch_id": str(p.target_batch_id), "window_id": str(p.window_id) if p.window_id else None,
         "repeat_term_id": str(p.repeat_term_id), "failed_ams_semester_id": str(p.failed_ams_semester_id), "admission_id": str(p.admission_id) if p.admission_id else None}
    d.update(extra or {})
    return d


async def list_placements(db: AsyncSession, status: Optional[str] = None) -> list[dict]:
    q = select(RepeatPlacement).order_by(RepeatPlacement.placed_at.desc())
    if status:
        q = q.where(RepeatPlacement.status == status)
    out = []
    for p in (await db.execute(q)).scalars().all():
        u, ob, tb, t = await db.get(User, p.student_id), await db.get(Batch, p.original_batch_id), await db.get(Batch, p.target_batch_id), await db.get(ProgrammeTerm, p.repeat_term_id)
        w = await db.get(AdmissionWindow, p.window_id) if p.window_id else None
        out.append(_placement_dict(p, {"student": u.full_name if u else None, "roll": u.student_roll if u else None, "original_batch": ob.name if ob else None,
                                       "target_batch": tb.name if tb else None, "repeat_term": t.label if t else None,
                                       "window": {"id": str(w.id), "status": w.status, "name": w.name} if w else None,
                                       "waiting": "window_not_created" if w is None else ("window_not_open" if w.status == "draft" else "ok")}))
    return out


async def identify(db: AsyncSession, *, programme_id=None, batch_id=None, limit: int = 500) -> list[dict]:
    """Master's / PhD students whose current term's published result exceeds the F-grade limit and who have no active placement - computed on demand, never stored."""
    q = (select(User, StudentProfile, StudentProgression, ProgrammeTerm).join(StudentProfile, StudentProfile.student_id == User.id)
         .join(Program, Program.id == User.program_id)
         .join(StudentProgression, (StudentProgression.student_id == User.id) & (StudentProgression.is_current.is_(True)))
         .join(ProgrammeTerm, ProgrammeTerm.id == StudentProgression.term_id)
         .where(Program.level.in_(("PG", "PhD")), StudentProgression.ams_semester_id.is_not(None)))
    if programme_id:
        q = q.where(User.program_id == programme_id)
    if batch_id:
        q = q.where(StudentProfile.batch_id == batch_id)
    out = []
    for u, pf, prog, term in (await db.execute(q.order_by(User.student_roll).limit(limit))).all():
        if await active_for_student(db, u.id):
            continue
        st = await compute_standing(db, u.id, prog.ams_semester_id, term.sequence_no)
        if st.state != REPEAT:
            continue
        b = await db.get(Batch, pf.batch_id)
        sem = await db.get(Semester, prog.ams_semester_id)
        out.append({"student_id": str(u.id), "name": u.full_name, "roll": u.student_roll, "batch": b.name if b else None, "repeat_term": term.label,
                    "ams_semester": sem.name if sem else None, "standing": st.as_dict()})
    return out


async def student_view(db: AsyncSession, student_id) -> Optional[dict]:
    """What the SAP student portal shows: the student's active repeat placement."""
    p = await active_for_student(db, student_id)
    if p is None:
        return None
    tb, t = await db.get(Batch, p.target_batch_id), await db.get(ProgrammeTerm, p.repeat_term_id)
    w = await db.get(AdmissionWindow, p.window_id) if p.window_id else None
    return {"status": p.status, "repeat_term": t.label if t else None, "target_batch": tb.name if tb else None,
            "window": {"id": str(w.id), "status": w.status, "name": w.name} if w else None}
