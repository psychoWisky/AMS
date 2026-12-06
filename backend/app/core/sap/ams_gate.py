"""AMS course-registration gate (AMS-SAP integration): subsequent-semester registration needs a CONFIRMED SAP admission.

AMS enforces this itself, in the backend (`POST /enrollment`, `POST /enrollment/register`, registration submit); the frontend only shows the result. The gate READS SAP records and
never writes any.

Scope - explicit and conservative:
  * Master's (PG) and PhD students only. UG is out of scope and never blocked by this gate.
  * A student WITHOUT a SAP profile is not covered (initial first-semester admission takes place outside SAP and AMS; so do programmes not onboarded to SAP).
  * A student whose SAP progression covers the semester being registered for is allowed. That includes the initial placement of a first-semester student, a confirmed
    admission and a repeat readmission - the progression row's `ams_semester_id` is the one explicit link between an AMS semester and SAP.
  * Everything else is BLOCKED with a specific reason; whatever can not be established is blocked too (fail closed), never silently allowed.
  * `SAP_REGISTRATION_GATE_ENABLED` (default OFF) switches the whole gate; switch it on only after the readiness report shows no unresolved mappings.

Already-created registrations are never removed by the gate."""
import logging
from dataclasses import dataclass
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.academic_standing import REPEAT, UNAVAILABLE, compute_standing, in_scope, programme_level
from app.core.config import settings
from app.core.sap import progression, repeat
from app.models.sap import AdmissionWindow, FeeObligation, Payment, ProgrammeTerm, Refund, SemesterAdmission, StudentProfile, StudentProgression

logger = logging.getLogger(__name__)

CONTACT = "Please contact the Incharge Academic Cell."
MESSAGES = {
    "SAP_ADMISSION_REQUIRED": "You can register for this semester only after your semester admission is confirmed in the SAP portal. Please apply there first.",
    "SAP_ADMISSION_PENDING": "Your semester admission is not confirmed yet. Please complete the steps in the SAP portal; registration opens once the administrator confirms it.",
    "SAP_ADMISSION_REVIEW": "Your semester admission needs review. " + CONTACT,
    "SAP_ADMISSION_REJECTED": "Your semester admission was rejected. " + CONTACT,
    "SAP_ADMISSION_REFUNDED": "Your semester admission payment was refunded and the admission is not confirmed. " + CONTACT,
    "SAP_ADMISSION_CANCELLED": "Your semester admission was cancelled. " + CONTACT,
    "ACADEMIC_STANDING_REPEAT": "You have more than the permitted number of F grades in {term} and must repeat it with the next batch. " + CONTACT,
    "REPEAT_AWAITING_BATCH": "You are a repeat student for {term}. You can apply for admission to it when the next batch reaches that semester. " + CONTACT,
    "REPEAT_WINDOW_OPEN": "You are a repeat student for {term} and your repeat admission is open. Please apply in the SAP portal.",
    "STANDING_UNAVAILABLE": "Your academic standing could not be verified, so registration is blocked. " + CONTACT,
    "SAP_SEMESTER_NOT_MAPPED": "Admission for this semester has not been set up yet. " + CONTACT,
    "SAP_STATUS_UNAVAILABLE": "Your admission status could not be checked right now, so registration is blocked. Please try again later or contact the Incharge Academic Cell.",
}
_PENDING = ("applied", "clearance_approved", "awaiting_confirmation")


@dataclass
class Gate:
    allowed: bool
    code: str
    message: Optional[str] = None
    status_code: int = 403
    admission_id: Optional[str] = None
    info: bool = False                   # a non-blocking notice (dashboard only)


def _blocked(code: str, term: Optional[str] = None, admission_id=None, status_code: int = 403) -> Gate:
    return Gate(False, code, MESSAGES[code].format(term=term or "the semester"), status_code, str(admission_id) if admission_id else None)


async def _refunded(db: AsyncSession, admission_id) -> bool:
    return bool(await db.scalar(
        select(Refund.id).join(Payment, Payment.id == Refund.payment_id).join(FeeObligation, FeeObligation.id == Payment.obligation_id)
        .where(FeeObligation.admission_id == admission_id, Refund.status == "succeeded").limit(1)))


def _admission_gate(adm: SemesterAdmission, refunded: bool) -> Optional[Gate]:
    if adm.status == "completed":
        return Gate(True, "completed_admission", admission_id=str(adm.id))
    if adm.status == "rejected":
        return _blocked("SAP_ADMISSION_REFUNDED" if refunded else "SAP_ADMISSION_REJECTED", admission_id=adm.id)
    if adm.status == "cancelled":
        return _blocked("SAP_ADMISSION_REFUNDED" if refunded else "SAP_ADMISSION_CANCELLED", admission_id=adm.id)
    if adm.status == "needs_review":
        return _blocked("SAP_ADMISSION_REVIEW", admission_id=adm.id)
    if adm.status in _PENDING:
        return _blocked("SAP_ADMISSION_PENDING", admission_id=adm.id)
    return None


async def _standing_gate(db: AsyncSession, student_id, cur, level) -> Optional[Gate]:
    term = await db.get(ProgrammeTerm, cur.term_id)
    st = await compute_standing(db, student_id, cur.ams_semester_id, term.sequence_no if term else None, level=level)
    if st.state == REPEAT:
        return _blocked("ACADEMIC_STANDING_REPEAT", term.label if term else None)
    if st.state == UNAVAILABLE and st.reason != "no_published_result":
        return _blocked("STANDING_UNAVAILABLE")        # e.g. the student's position is not mapped to an AMS semester: a data problem, so say so
    return None                                        # "no published result yet" is the normal state mid-semester: the student simply has no admission to the next one yet


async def registration_gate(db: AsyncSession, student, semester_id) -> Gate:
    if not settings.SAP_REGISTRATION_GATE_ENABLED:
        return Gate(True, "gate_off")
    level = await programme_level(db, student.id)
    if not in_scope(level):
        return Gate(True, "not_in_scope")
    profile = await db.get(StudentProfile, student.id)
    if profile is None:
        return Gate(True, "not_in_sap")
    cur = await progression.get_current(db, student.id)
    if cur is None:
        return _blocked("SAP_STATUS_UNAVAILABLE", status_code=503)
    if await db.scalar(select(StudentProgression.id).where(StudentProgression.student_id == student.id, StudentProgression.ams_semester_id == semester_id).limit(1)):
        return Gate(True, "placed")
    term = await db.get(ProgrammeTerm, cur.term_id)
    placement = await repeat.active_for_student(db, student.id)
    if placement is not None:
        rt = await db.get(ProgrammeTerm, placement.repeat_term_id)
        w = await db.get(AdmissionWindow, placement.window_id) if placement.window_id else None
        return _blocked("REPEAT_WINDOW_OPEN" if (w is not None and w.status == "open") else "REPEAT_AWAITING_BATCH", rt.label if rt else None)
    adm = (await db.execute(
        select(SemesterAdmission).join(AdmissionWindow, AdmissionWindow.id == SemesterAdmission.window_id)
        .where(SemesterAdmission.student_id == student.id, AdmissionWindow.ams_semester_id == semester_id).order_by(SemesterAdmission.created_at.desc()).limit(1))).scalar_one_or_none()
    if adm is not None:
        g = _admission_gate(adm, await _refunded(db, adm.id) if adm.status in ("rejected", "cancelled") else False)
        if g is not None:
            return g
    g = await _standing_gate(db, student.id, cur, level)
    if g is not None:
        return g
    mapped = await db.scalar(select(AdmissionWindow.id).where(AdmissionWindow.batch_id == profile.batch_id, AdmissionWindow.ams_semester_id == semester_id).limit(1))
    return _blocked("SAP_ADMISSION_REQUIRED" if mapped else "SAP_SEMESTER_NOT_MAPPED", term.label if term else None)


async def enforce(db: AsyncSession, student, semester_id) -> None:
    """Raise 403 (or 503 when the status can not be established) unless the student may register for `semester_id`. Fail closed on ANY unexpected error."""
    try:
        gate = await registration_gate(db, student, semester_id)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - never silently permit registration when the admission status can not be established
        logger.exception("SAP registration gate failed for student %s", getattr(student, "id", None))
        raise HTTPException(503, MESSAGES["SAP_STATUS_UNAVAILABLE"], headers={"X-SAP-Gate-Code": "SAP_STATUS_UNAVAILABLE"})
    if not gate.allowed:
        raise HTTPException(gate.status_code, gate.message, headers={"X-SAP-Gate-Code": gate.code})


async def dashboard_status(db: AsyncSession, student) -> dict:
    """What the AMS student dashboard shows: nothing for students the gate does not concern, a message otherwise."""
    ok = {"state": "ok", "code": None, "message": None}
    try:
        if not settings.SAP_REGISTRATION_GATE_ENABLED:
            return ok
        level = await programme_level(db, student.id)
        if not in_scope(level) or await db.get(StudentProfile, student.id) is None:
            return ok
        cur = await progression.get_current(db, student.id)
        if cur is None:
            g = _blocked("SAP_STATUS_UNAVAILABLE", status_code=503)
        else:
            placement = await repeat.active_for_student(db, student.id)
            g = None
            if placement is not None:
                rt = await db.get(ProgrammeTerm, placement.repeat_term_id)
                w = await db.get(AdmissionWindow, placement.window_id) if placement.window_id else None
                g = _blocked("REPEAT_WINDOW_OPEN" if (w is not None and w.status == "open") else "REPEAT_AWAITING_BATCH", rt.label if rt else None)
            else:
                latest = (await db.execute(select(SemesterAdmission).where(SemesterAdmission.student_id == student.id).order_by(SemesterAdmission.created_at.desc()).limit(1))).scalar_one_or_none()
                if latest is not None and latest.status != "completed":
                    g = _admission_gate(latest, await _refunded(db, latest.id) if latest.status in ("rejected", "cancelled") else False)
                    if g is not None and latest.status in _PENDING:
                        g.info = True
                elif latest is None or latest.status == "completed":
                    g = await _standing_gate(db, student.id, cur, level)
        if g is None or g.allowed:
            return ok
        return {"state": "info" if g.info else "blocked", "code": g.code, "message": g.message}
    except Exception:  # noqa: BLE001
        logger.exception("SAP dashboard status failed for student %s", getattr(student, "id", None))
        return {"state": "blocked", "code": "SAP_STATUS_UNAVAILABLE", "message": MESSAGES["SAP_STATUS_UNAVAILABLE"]}
