"""Student academic progression. `change_progression` is the ONLY code allowed to write `ams_sap_student_progression`.

History is append-only: a change closes the student's current row and inserts a new current one in the same transaction, under a
row lock on the current row. The database additionally guarantees exactly one current row per student (partial unique index), that a
row can only ever be closed (never edited or deleted) and that the term belongs to the student's structure (migration 0058)."""
import uuid
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.sap.common import need_remark, now
from app.core.sap.sap_audit import audit
from app.models.sap import PROGRESSION_CAUSES, ProgrammeTerm, StudentProfile, StudentProgression

_INITIAL_CAUSES = ("import", "admin_assign")
_LATER_CAUSES = ("admission", "manual_promote", "manual_demote", "correction", "repeat_admission")


async def get_current(db: AsyncSession, student_id, *, lock: bool = False) -> Optional[StudentProgression]:
    q = select(StudentProgression).where(StudentProgression.student_id == student_id, StudentProgression.is_current.is_(True))
    if lock:
        q = q.with_for_update()
    return (await db.execute(q)).scalar_one_or_none()


async def history(db: AsyncSession, student_id) -> list[StudentProgression]:
    return list((await db.execute(
        select(StudentProgression).where(StudentProgression.student_id == student_id).order_by(StudentProgression.effective_from, StudentProgression.created_at)
    )).scalars().all())


async def change_progression(
    db: AsyncSession, *, student_id, term_id, cause: str, actor_id, reason: Optional[str] = None,
    admission_id=None, state: str = "active", ams_semester_id=None,
) -> StudentProgression:
    if cause not in PROGRESSION_CAUSES:
        raise HTTPException(422, "Unknown progression cause.")
    profile = await db.get(StudentProfile, student_id)
    if not profile:
        raise HTTPException(409, "The student has no SAP profile (batch and structure) yet.")
    term = await db.get(ProgrammeTerm, term_id)
    if not term or term.structure_id != profile.structure_id:
        raise HTTPException(422, "The term does not belong to the student's programme structure.")
    current = await get_current(db, student_id, lock=True)
    if current is None:
        if cause not in _INITIAL_CAUSES:
            raise HTTPException(409, "The student has no current position; use an initial assignment.")
    else:
        if cause not in _LATER_CAUSES:
            raise HTTPException(409, "The student already has a current position; use a later progression cause.")
        if current.term_id == term_id and state == current.state:
            # The same term again is legitimate in exactly two cases: a repeat student's readmission to the term they are repeating, and a correction that only records
            # which AMS semester the current term covers (the AMS-semester mapping).
            mapping_only = cause == "correction" and ams_semester_id is not None and ams_semester_id != current.ams_semester_id
            if cause != "repeat_admission" and not mapping_only:
                raise HTTPException(409, "The student is already at that term.")
    if cause == "correction":
        reason = need_remark(reason, "A reason")
    if cause in ("admission", "repeat_admission") and admission_id is None:
        raise HTTPException(500, "An admission progression must reference its admission.")
    t = now()
    if current is not None:
        await db.execute(update(StudentProgression).where(StudentProgression.id == current.id).values(is_current=False, effective_to=t))
        await db.flush()
    row = StudentProgression(
        student_id=student_id, term_id=term_id, state=state, is_current=True, effective_from=t, effective_to=None, cause=cause,
        admission_id=admission_id, changed_by=actor_id, reason=(reason or None), ams_semester_id=ams_semester_id,
    )
    db.add(row)
    await db.flush()
    audit(db, actor_id, "progression.change", "student_progression", row.id, actor_kind="SAP_ADMIN",
          old={"term_id": current.term_id if current else None}, new={"term_id": term_id, "cause": cause},
          meta={"student_id": student_id, "reason": reason, "admission_id": admission_id, "ams_semester_id": ams_semester_id})
    return row
