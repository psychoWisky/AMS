"""Programme-specific ORIGINAL admission batches, the student's SAP profile, and two-person batch corrections.

The authoritative batch is the `StudentProfile.batch_id` an administrator assigns after review. It is NEVER derived from the mutable AMS
student fields (`admission_year`, `academic_year_id`); `User.program_id` is only used as a consistency check. The batch (and structure)
are immutable under ordinary operations; the only way to change the batch is a correction requested by one SAP administrator and
approved by a DIFFERENT one."""
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import student_user_clause
from app.core.sap import mapping, progression, repeat
from app.core.sap.common import need_remark, now
from app.core.sap.sap_audit import audit
from app.models.academic import AcademicCalendar, Semester
from app.models.sap import (
    ADMISSION_TERMINAL, Batch, BatchCorrection, ProgrammeStructure, ProgrammeTerm, SemesterAdmission, StudentProfile,
)
from app.models.user import Program, User


async def create_batch(db: AsyncSession, actor, programme_id, calendar_id, name: str) -> Batch:
    name = (name or "").strip()
    if not name:
        raise HTTPException(422, "A batch name is required.")
    prog = await db.get(Program, programme_id)
    if not prog or not prog.is_active:
        raise HTTPException(404, "Active programme not found.")
    if not await db.get(AcademicCalendar, calendar_id):
        raise HTTPException(404, "Academic calendar not found.")
    b = Batch(programme_id=programme_id, admission_calendar_id=calendar_id, name=name, status="active", created_by=actor.id)
    db.add(b)
    await db.flush()
    audit(db, actor, "batch.create", "batch", b.id, new={"programme_id": programme_id, "calendar_id": calendar_id, "name": name})
    return b


async def validate_assignment(db: AsyncSession, student_id, batch_id, structure_id, term_id, ams_semester_id=None) -> tuple[list[str], dict]:
    """Every reason an assignment would be refused (empty = OK) plus the loaded objects. Used by preview AND confirm: the server
    never trusts an earlier preview."""
    errs: list[str] = []
    objs: dict = {}
    student = (await db.execute(select(User).where(User.id == student_id, student_user_clause()))).scalar_one_or_none()
    batch = await db.get(Batch, batch_id)
    structure = await db.get(ProgrammeStructure, structure_id)
    term = await db.get(ProgrammeTerm, term_id)
    if not student:
        errs.append("Student not found.")
    else:
        if not student.is_active:
            errs.append("The student account is inactive.")
        if student.program_id is None:
            errs.append("The student has no programme in AMS.")
    if not batch:
        errs.append("Batch not found.")
    elif batch.status != "active":
        errs.append("The batch is closed.")
    if not structure:
        errs.append("Structure not found.")
    elif structure.status != "active":
        errs.append("The structure is not active.")
    if not term:
        errs.append("Term not found.")
    elif structure and term.structure_id != structure.id:
        errs.append("The term does not belong to the structure.")
    if student and batch and structure:
        if student.program_id != batch.programme_id:
            errs.append("The student's AMS programme differs from the batch's programme.")
        if structure.programme_id != batch.programme_id:
            errs.append("The structure belongs to a different programme than the batch.")
    if student and (await db.get(StudentProfile, student_id)):
        errs.append("The student already has a SAP profile (use a correction to change the batch).")
    if ams_semester_id is not None and student and batch and term:
        # Optional: the AMS semester the initial placement covers (Master's / PhD only). Validated, never guessed.
        from app.core.academic_standing import programme_level
        level = await programme_level(db, student_id)
        errs.extend(await mapping.semester_problems(db, level=level, batch=batch, term=term, semester=await db.get(Semester, ams_semester_id)))
    objs.update(student=student, batch=batch, structure=structure, term=term)
    return errs, objs


async def assign_student(db: AsyncSession, actor, student_id, batch_id, structure_id, term_id, reason: Optional[str] = None, ams_semester_id=None) -> StudentProfile:
    errs, objs = await validate_assignment(db, student_id, batch_id, structure_id, term_id, ams_semester_id)
    if errs:
        raise HTTPException(422, " ".join(errs))
    profile = StudentProfile(student_id=student_id, programme_id=objs["batch"].programme_id, batch_id=batch_id, structure_id=structure_id, created_by=actor.id)
    db.add(profile)
    await db.flush()
    await progression.change_progression(db, student_id=student_id, term_id=term_id, cause="admin_assign", actor_id=actor.id, reason=reason, ams_semester_id=ams_semester_id)
    audit(db, actor, "student.assign", "student_profile", student_id, new={"batch_id": batch_id, "structure_id": structure_id, "term_id": term_id})
    return profile


async def request_correction(db: AsyncSession, actor, student_id, to_batch_id, reason: str) -> BatchCorrection:
    reason = need_remark(reason, "A reason")
    profile = await db.get(StudentProfile, student_id)
    if not profile:
        raise HTTPException(404, "The student has no SAP profile.")
    to_batch = await db.get(Batch, to_batch_id)
    if not to_batch or to_batch.status != "active":
        raise HTTPException(404, "Active target batch not found.")
    if to_batch.programme_id != profile.programme_id:
        raise HTTPException(422, "The target batch belongs to a different programme.")
    if to_batch.id == profile.batch_id:
        raise HTTPException(422, "The student is already in that batch.")
    if await repeat.active_for_student(db, student_id):
        raise HTTPException(409, "The student has an active repeat placement; cancel it before correcting the batch (a repeat student keeps their original batch).")
    c = BatchCorrection(student_id=student_id, from_batch_id=profile.batch_id, to_batch_id=to_batch_id, reason=reason, status="pending", requested_by=actor.id)
    db.add(c)
    await db.flush()
    audit(db, actor, "batch_correction.request", "batch_correction", c.id, new={"student_id": student_id, "from": profile.batch_id, "to": to_batch_id, "reason": reason})
    return c


async def decide_correction(db: AsyncSession, actor, correction_id, approve: bool, remark: Optional[str]) -> BatchCorrection:
    c = (await db.execute(select(BatchCorrection).where(BatchCorrection.id == correction_id).with_for_update())).scalar_one_or_none()
    if not c:
        raise HTTPException(404, "Correction not found.")
    if c.status != "pending":
        raise HTTPException(409, "This correction has already been decided.")
    if c.requested_by == actor.id:
        raise HTTPException(403, "A correction must be decided by a different administrator than the one who requested it.")
    if not approve:
        remark = need_remark(remark, "A remark")
    c.status, c.decided_by, c.decided_at, c.decision_remark = ("approved" if approve else "rejected"), actor.id, now(), (remark or None)
    if approve:
        profile = (await db.execute(select(StudentProfile).where(StudentProfile.student_id == c.student_id).with_for_update())).scalar_one_or_none()
        if not profile or profile.batch_id != c.from_batch_id:
            raise HTTPException(409, "The student's batch changed since the request; submit a new correction.")
        open_admissions = (await db.execute(select(func.count()).select_from(SemesterAdmission).where(
            SemesterAdmission.student_id == c.student_id, SemesterAdmission.status.notin_(ADMISSION_TERMINAL)
        ))).scalar_one()
        if open_admissions:
            raise HTTPException(409, "The student has an open admission; resolve it before correcting the batch.")
        # The only place the batch changes: an explicit, transaction-local database permission, switched off again straight after.
        await db.execute(text("SELECT set_config('sap.allow_profile_update', 'on', true)"))
        profile.batch_id = c.to_batch_id
        await db.flush()
        await db.execute(text("SELECT set_config('sap.allow_profile_update', 'off', true)"))
    await db.flush()
    audit(db, actor, "batch_correction.approve" if approve else "batch_correction.reject", "batch_correction", c.id,
          new={"status": c.status, "student_id": c.student_id, "to": c.to_batch_id}, meta={"remark": remark})
    return c
