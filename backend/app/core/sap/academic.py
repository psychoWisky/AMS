"""Academic-standing checks for SAP decisions (AMS-SAP integration): eligibility, application and confirmation.

`evaluate` asks AMS for the student's standing (the latest PUBLISHED result of the semester they are in, `app.core.academic_standing`), records the answer as an append-only
snapshot (`ams_sap_standing_checks`) and says whether the student may go on. It is the ONLY place SAP consumes academic standing.

* Master's / PhD windows only. A UG programme gets `not_applicable` and is never blocked.
* Enforcement is `SAP_STANDING_ENFORCED` (default OFF): when off, the standing is still recorded and shown but never blocks, so the setting can be switched on only after every
  mapping is in place. When on, a student whose standing is `repeat` or `unavailable` is refused - fail closed.
* A repeat student PLACED into this window (`repeat.py`) is evaluated by the placement instead of the standing (their standing IS `repeat`; the placement is the decision).
  A placed student in any OTHER window is refused: they wait for their placement's batch.
* A result that changes between stages is handled by simply re-evaluating at every stage: eligibility, then application, then confirmation each look at the standing AS IT IS
  THEN, and each leaves its own snapshot. A change at confirmation sends the admission to `needs_review`; an admission that is already CONFIRMED is never revisited."""
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.academic_standing import NOT_APPLICABLE, REPEAT, Standing, compute_standing, in_scope
from app.core.config import settings
from app.core.sap import progression, repeat
from app.models.sap import AdmissionStandingCheck, AdmissionWindow, ProgrammeTerm, RepeatPlacement
from app.models.user import Program

_REASONS = {
    "semester_not_mapped": "the student's current position is not mapped to an AMS semester yet",
    "term_unknown": "the student's current term is unknown",
    "no_published_result": "there is no PUBLISHED result for that semester yet",
}


@dataclass
class Evaluation:
    allowed: bool                       # the student may proceed (always True when enforcement is off or the programme is out of scope)
    would_allow: bool                   # the answer if enforcement were on
    enforced: bool
    basis: str                          # standing | repeat_placement | not_applicable
    standing: Optional[Standing] = None
    placement: Optional[RepeatPlacement] = None
    code: Optional[str] = None
    message: Optional[str] = None

    def as_dict(self) -> dict:
        return {"allowed": self.allowed, "would_allow": self.would_allow, "enforced": self.enforced, "basis": self.basis, "code": self.code, "message": self.message,
                "standing": self.standing.as_dict() if self.standing else None, "placement_id": str(self.placement.id) if self.placement else None}


async def window_level(db: AsyncSession, window: AdmissionWindow) -> Optional[str]:
    return (await db.execute(select(Program.level).where(Program.id == window.programme_id))).scalar_one_or_none()


def standing_message(standing: Standing, term_label: Optional[str]) -> tuple[str, str]:
    if standing.state == REPEAT:
        return "standing_repeat", (f"The student has {standing.f_count} F grade(s) in {term_label or 'the current semester'}, more than the {standing.limit} permitted, and must repeat that "
                                    "semester with the next batch.")
    return "standing_unavailable", ("The student's academic standing could not be established because " + _REASONS.get(standing.reason or "", f"of '{standing.reason}'")
                                    + ". It is required for Master's and PhD admissions.")


async def evaluate(db: AsyncSession, *, student_id, window: AdmissionWindow, stage: str, actor=None, admission=None, persist: bool = True) -> Evaluation:
    level = await window_level(db, window)
    if not in_scope(level):
        return Evaluation(True, True, False, "not_applicable", standing=Standing(NOT_APPLICABLE, reason="programme_level_not_in_scope"))
    enforced = bool(settings.SAP_STANDING_ENFORCED)
    placement = await repeat.active_for_window(db, student_id, window.id)
    other = None if placement is not None else await repeat.active_for_student(db, student_id)
    if placement is not None:
        if placement.repeat_term_id == window.target_term_id and placement.target_batch_id == window.batch_id:
            ev = Evaluation(True, True, enforced, "repeat_placement", placement=placement)
        else:
            ev = Evaluation(False, False, enforced, "repeat_placement", placement=placement, code="placement_mismatch",
                            message="The student's repeat placement is for a different term or batch than this window.")
    elif other is not None:
        ev = Evaluation(False, False, enforced, "repeat_placement", placement=other, code="repeat_awaiting_batch",
                        message="The student is a repeat student placed with another batch and can apply only in that batch's window for the repeated semester.")
    else:
        cur = await progression.get_current(db, student_id)
        term = await db.get(ProgrammeTerm, cur.term_id) if cur is not None else None
        standing = await compute_standing(db, student_id, cur.ams_semester_id if cur else None, term.sequence_no if term else None, level=level)
        if standing.blocks_progression:
            code, msg = standing_message(standing, term.label if term else None)
            ev = Evaluation(False, False, enforced, "standing", standing=standing, code=code, message=msg)
        else:
            ev = Evaluation(True, True, enforced, "standing", standing=standing)
    ev.allowed = ev.would_allow or not enforced
    if persist:
        await record(db, student_id=student_id, window_id=window.id, stage=stage, ev=ev, actor=actor, admission=admission)
    return ev


async def record(db: AsyncSession, *, student_id, window_id, stage: str, ev: Evaluation, actor=None, admission=None) -> AdmissionStandingCheck:
    s = ev.standing
    chk = AdmissionStandingCheck(
        student_id=student_id, window_id=window_id, admission_id=getattr(admission, "id", None), stage=stage, basis=ev.basis,
        state=(s.state if s else ("repeat" if ev.basis == "repeat_placement" else "not_applicable")), allowed=ev.allowed, enforced=ev.enforced,
        reason=ev.message or (s.reason if s else None), f_count=s.f_count if s else None, f_limit=s.limit if s else None, term_sequence_no=s.term_sequence_no if s else None,
        ams_semester_id=s.ams_semester_id if s else None, result_id=s.result_id if s else None, result_version_id=s.result_version_id if s else None,
        result_version=s.result_version if s else None, withheld=s.withheld if s else None, checked_by=getattr(actor, "id", None))
    db.add(chk)
    await db.flush()
    return chk
