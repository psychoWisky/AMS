"""The explicit mapping between an AMS calendar semester and a SAP programme term (AMS-SAP integration).

Nothing here guesses: a student's progression row and an admission window each carry an `ams_semester_id` that a SAP administrator chooses; this module only VALIDATES the
choice and lets an administrator find and fix the rows that are not mapped yet. It applies to Master's (PG) and PhD programmes only; UG is out of scope.

Compatibility rules for a chosen AMS semester S against a SAP term T of a student of batch B (programme P):
  * P must be a Master's / PhD programme;
  * S's academic year can not be EARLIER than the earliest one in which T can happen for batch B: the batch's admission year + (T's year number - 1);
  * NO assumption is made about odd/even semester types: which AMS semester a SAP term corresponds to is always the administrator's explicit choice (AVFU decision);
  * the same student can not map one AMS semester to two DIFFERENT terms.
"""
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.academic_standing import in_scope, programme_level
from app.core.config import settings
from app.core.sap import progression
from app.core.sap.common import need_remark
from app.models.academic import AcademicCalendar, Semester
from app.models.sap import AdmissionWindow, Batch, ProgrammeTerm, StudentProfile, StudentProgression
from app.models.user import Program, User


async def semester_problems(db: AsyncSession, *, level: Optional[str], batch: Optional[Batch], term: ProgrammeTerm, semester: Optional[Semester]) -> list[str]:
    """Why `semester` can not be the AMS semester of `term` for a student of `batch` (empty list = compatible)."""
    if semester is None:
        return ["The AMS semester was not found."]
    problems: list[str] = []
    if semester.sem_type == "ug":
        problems.append("The UG session record is not an AMS semester.")
    if not in_scope(level):
        problems.append("AMS semester mapping applies to Master's and PhD programmes only.")
    sem_cal = await db.get(AcademicCalendar, semester.calendar_id)
    if batch is not None and sem_cal is not None:
        b_cal = await db.get(AcademicCalendar, batch.admission_calendar_id)
        if b_cal is not None and sem_cal.start_date.year < b_cal.start_date.year + (term.year_no - 1):
            problems.append(f"{sem_cal.academic_year} is earlier than the first academic year in which {term.label} can happen for this batch (admitted {b_cal.academic_year}).")
    return problems


async def student_context(db: AsyncSession, student_id):
    student = await db.get(User, student_id)
    profile = await db.get(StudentProfile, student_id)
    if student is None or profile is None:
        raise HTTPException(404, "The student has no SAP profile.")
    cur = await progression.get_current(db, student_id, lock=True)
    if cur is None:
        raise HTTPException(409, "The student has no current SAP position.")
    term = await db.get(ProgrammeTerm, cur.term_id)
    batch = await db.get(Batch, profile.batch_id)
    return student, profile, cur, term, batch


async def set_student_mapping(db: AsyncSession, actor, student_id, ams_semester_id, reason: Optional[str]) -> StudentProgression:
    """Map (or re-map) the AMS semester the student's CURRENT progression row covers. Progression rows are append-only, so this appends a `correction` row for the same term
    that carries the semester; the earlier row is closed and stays in the history."""
    reason = need_remark(reason, "A reason")
    student, profile, cur, term, batch = await student_context(db, student_id)
    level = await programme_level(db, student_id)
    if not in_scope(level):
        raise HTTPException(422, "AMS semester mapping applies to Master's and PhD students only.")
    semester = await db.get(Semester, ams_semester_id)
    problems = await semester_problems(db, level=level, batch=batch, term=term, semester=semester)
    if problems:
        raise HTTPException(422, " ".join(problems))
    if cur.ams_semester_id == ams_semester_id:
        raise HTTPException(409, "The student's current position is already mapped to that AMS semester.")
    clash = await db.scalar(select(StudentProgression.id).where(StudentProgression.student_id == student_id, StudentProgression.ams_semester_id == ams_semester_id,
                                                                  StudentProgression.term_id != term.id))
    if clash:
        raise HTTPException(409, "That AMS semester is already recorded for this student against a different term.")
    return await progression.change_progression(db, student_id=student_id, term_id=term.id, cause="correction", actor_id=actor.id, reason=reason, ams_semester_id=ams_semester_id)


async def mapping_detail(db: AsyncSession, student_id) -> dict:
    student = await db.get(User, student_id)
    profile = await db.get(StudentProfile, student_id)
    if student is None or profile is None:
        raise HTTPException(404, "The student has no SAP profile.")
    level = await programme_level(db, student_id)
    cur = await progression.get_current(db, student_id)
    term = await db.get(ProgrammeTerm, cur.term_id) if cur else None
    batch = await db.get(Batch, profile.batch_id)
    hist = []
    for h in await progression.history(db, student_id):
        sem = await db.get(Semester, h.ams_semester_id) if h.ams_semester_id else None
        t = await db.get(ProgrammeTerm, h.term_id)
        hist.append({"id": str(h.id), "term": t.label if t else None, "cause": h.cause, "is_current": h.is_current, "effective_from": h.effective_from.isoformat() if h.effective_from else None,
                     "ams_semester_id": str(h.ams_semester_id) if h.ams_semester_id else None, "ams_semester": sem.name if sem else None})
    candidates = []
    if in_scope(level) and term is not None:
        for sem, cal in (await db.execute(select(Semester, AcademicCalendar).join(AcademicCalendar, AcademicCalendar.id == Semester.calendar_id)
                                          .where(Semester.sem_type != "ug").order_by(AcademicCalendar.start_date, Semester.start_date))).all():
            probs = await semester_problems(db, level=level, batch=batch, term=term, semester=sem)
            candidates.append({"id": str(sem.id), "name": sem.name, "sem_type": sem.sem_type, "academic_year": cal.academic_year, "compatible": not probs, "problems": probs})
    cur_sem = await db.get(Semester, cur.ams_semester_id) if cur and cur.ams_semester_id else None
    return {
        "student": {"id": str(student.id), "name": student.full_name, "roll": student.student_roll, "programme_level": level, "in_scope": in_scope(level)},
        "current_term": {"id": str(term.id), "label": term.label, "sequence_no": term.sequence_no} if term else None,
        "mapping": {"ams_semester_id": str(cur.ams_semester_id), "ams_semester": cur_sem.name if cur_sem else None} if cur and cur.ams_semester_id else None,
        "history": hist, "candidates": candidates,
    }


async def mapping_list(db: AsyncSession, *, programme_id=None, batch_id=None, q: Optional[str] = None, only_unmapped: bool = False, limit: int = 200, offset: int = 0) -> dict:
    """Master's / PhD students with a SAP profile, their current term and whether it is mapped to an AMS semester."""
    qry = (select(User, StudentProfile, StudentProgression, ProgrammeTerm, Program, Batch)
           .join(StudentProfile, StudentProfile.student_id == User.id).join(Program, Program.id == User.program_id)
           .join(Batch, Batch.id == StudentProfile.batch_id)
           .outerjoin(StudentProgression, (StudentProgression.student_id == User.id) & (StudentProgression.is_current.is_(True)))
           .outerjoin(ProgrammeTerm, ProgrammeTerm.id == StudentProgression.term_id)
           .where(Program.level.in_(("PG", "PhD"))))
    if programme_id:
        qry = qry.where(User.program_id == programme_id)
    if batch_id:
        qry = qry.where(StudentProfile.batch_id == batch_id)
    if q:
        like = f"%{q.strip()}%"
        qry = qry.where((User.student_roll.ilike(like)) | (User.first_name.ilike(like)) | (User.last_name.ilike(like)) | (User.email.ilike(like)))
    if only_unmapped:
        qry = qry.where(StudentProgression.ams_semester_id.is_(None))
    rows = (await db.execute(qry.order_by(Batch.name, User.student_roll).limit(limit).offset(offset))).all()
    ids = [r[2].ams_semester_id for r in rows if r[2] is not None and r[2].ams_semester_id]
    sems = {s.id: s for s in (await db.execute(select(Semester).where(Semester.id.in_(ids)))).scalars().all()} if ids else {}
    items = []
    for u, pf, prog, term, p, b in rows:
        sem = sems.get(prog.ams_semester_id) if prog is not None and prog.ams_semester_id else None
        items.append({
            "student_id": str(u.id), "name": u.full_name, "roll": u.student_roll, "programme": p.name, "programme_level": p.level, "batch": b.name,
            "current_term": {"id": str(term.id), "label": term.label, "sequence_no": term.sequence_no} if term else None,
            "ams_semester_id": str(prog.ams_semester_id) if prog is not None and prog.ams_semester_id else None, "ams_semester": sem.name if sem else None,
            "status": "no_position" if prog is None else ("mapped" if prog.ams_semester_id else "unmapped"),
        })
    return {"items": items}


async def readiness(db: AsyncSession, *, list_limit: int = 500) -> dict:
    """What must be true before enforcement is switched on: every Master's / PhD student with a SAP profile has a current SAP position that is mapped to an AMS semester,
    and every non-closed Master's / PhD window is mapped. Lists the unresolved ones (capped at `list_limit`; the counts are exact)."""
    pg = Program.level.in_(("PG", "PhD"))
    # every in-scope student WITH a SAP profile; a student without a current position counts as unresolved too
    base = (select(User.id, User.student_roll, User.first_name, User.last_name, StudentProgression.ams_semester_id, StudentProgression.id.label("pid"), ProgrammeTerm.label)
            .join(StudentProfile, StudentProfile.student_id == User.id).join(Program, Program.id == User.program_id)
            .outerjoin(StudentProgression, (StudentProgression.student_id == User.id) & (StudentProgression.is_current.is_(True)))
            .outerjoin(ProgrammeTerm, ProgrammeTerm.id == StudentProgression.term_id).where(pg))
    total = (await db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
    bad = base.where(StudentProgression.ams_semester_id.is_(None))
    rows = (await db.execute(bad.order_by(User.student_roll).limit(list_limit))).all()
    unresolved = (await db.execute(select(func.count()).select_from(bad.subquery()))).scalar_one()
    no_position = (await db.execute(select(func.count()).select_from(bad.where(StudentProgression.id.is_(None)).subquery()))).scalar_one()
    wbase = (select(AdmissionWindow.id, AdmissionWindow.name, AdmissionWindow.status, AdmissionWindow.ams_semester_id)
             .join(Program, Program.id == AdmissionWindow.programme_id).where(pg, AdmissionWindow.status != "closed"))
    wtotal = (await db.execute(select(func.count()).select_from(wbase.subquery()))).scalar_one()
    wbad = wbase.where(AdmissionWindow.ams_semester_id.is_(None))
    wrows = (await db.execute(wbad.order_by(AdmissionWindow.name).limit(list_limit))).all()
    wun = (await db.execute(select(func.count()).select_from(wbad.subquery()))).scalar_one()
    return {
        "standing_enforced": bool(settings.SAP_STANDING_ENFORCED), "registration_gate_enabled": bool(settings.SAP_REGISTRATION_GATE_ENABLED),
        "students_in_scope": total, "students_unmapped": unresolved, "students_without_position": no_position, "open_windows_in_scope": wtotal, "open_windows_unmapped": wun,
        "unmapped_students": [{"student_id": str(r[0]), "roll": r[1], "name": f"{r[2] or ''} {r[3] or ''}".strip(), "current_term": r[6], "status": "no_position" if r[5] is None else "unmapped"} for r in rows],
        "unmapped_windows": [{"window_id": str(r[0]), "name": r[1], "status": r[2]} for r in wrows],
        "ready_for_enforcement": unresolved == 0 and wun == 0,
    }
