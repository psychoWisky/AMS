"""Semester admission: application, status projection, and the administrator's FINAL confirmation.

POLICY (AVFU, Phase 3): a REJECTED admission is final for the student - `uq_sap_admission_active_target` and `uq_sap_admission_student_window`
count it, so the student cannot apply again for that target/window - EXCEPT that a SAP Administrator may REOPEN it (`reopen`): the SAME admission
row returns to a non-terminal status with a mandatory remark, an immutable reopening record (`ams_sap_admission_reopenings`) and the original
rejection preserved (audit log + snapshot). No second admission, obligation or payment is ever created, so the unique indexes are unchanged.
The exact exceptional-circumstance rules beyond the checks below remain subject to AVFU clarification.

Academic progression, semester admission and AMS course enrolment are three different things. This module never touches AMS course
registrations. Admission is `completed` only by an explicit SAP administrator confirmation (`confirm`), which re-checks everything
inside its own transaction and advances SAP progression through `progression.change_progression` in the same transaction.
A confirmed payment never completes an admission by itself, and rejecting an admission never reverses a confirmed payment.

Status flow:  applied -> clearance_approved -> awaiting_confirmation -> completed | rejected     (needs_review / cancelled on the side)
`recompute_status` derives the non-terminal status from clearance (append-only history) and the confirmed payment, so a reopened
clearance moves the admission back without touching the payment.

Lock order (everywhere): payment -> fee obligation -> clearance case -> admission -> student's current progression."""
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.email import enqueue_email
from app.core.sap import clearance, progression, windows
from app.core.sap.common import need_remark, now
from app.core.sap.sap_audit import audit
from app.models.sap import (
    ADMISSION_TERMINAL, AdmissionEligibility, AdmissionReopening, AdmissionWindow, ClearanceCase, FeeObligation, Payment, PaymentConfirmation, ProgrammeTerm,
    SemesterAdmission, StudentProfile,
)
from app.models.user import User

_OPEN_UNRESOLVED = ("initiated", "pending", "gateway_verified", "awaiting_offline_review", "needs_review")


async def get(db: AsyncSession, admission_id, *, lock: bool = False) -> SemesterAdmission:
    q = select(SemesterAdmission).where(SemesterAdmission.id == admission_id)
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)        # a waiter must see the row AS COMMITTED by the winner, not its stale copy
    a = (await db.execute(q)).scalar_one_or_none()
    if not a:
        raise HTTPException(404, "Admission not found.")
    return a


async def confirmed_payment(db: AsyncSession, admission_id) -> Optional[Payment]:
    """The administrator-confirmed payment of the admission's (non-cancelled) obligation, if any."""
    return (await db.execute(
        select(Payment).join(FeeObligation, FeeObligation.id == Payment.obligation_id)
        .join(PaymentConfirmation, PaymentConfirmation.payment_id == Payment.id)
        .where(FeeObligation.admission_id == admission_id, FeeObligation.status == "paid", Payment.status == "confirmed")
    )).scalar_one_or_none()


async def projected_status(db: AsyncSession, adm: SemesterAdmission) -> tuple[str, Optional[Payment]]:
    """The non-terminal status implied by the append-only clearance history and the administrator-confirmed payment."""
    ok = await clearance.is_approved(db, adm.id)
    paid = await confirmed_payment(db, adm.id)
    return ("awaiting_confirmation" if (ok and paid) else "clearance_approved" if ok else "applied"), paid


async def recompute_status(db: AsyncSession, adm: SemesterAdmission) -> SemesterAdmission:
    if adm.status in ADMISSION_TERMINAL or adm.status == "needs_review":
        return adm
    new, paid = await projected_status(db, adm)
    if paid and adm.payment_confirmed_at is None:
        adm.payment_confirmed_at = paid.confirmed_at or now()
    if new != adm.status:
        adm.status = new
    await db.flush()
    return adm


async def stale_state_reason(db: AsyncSession, adm: SemesterAdmission, cur) -> Optional[str]:
    """Re-validates the student's CURRENT state at confirmation (not just their state when they applied). Returns the reason the admission
    must not complete (-> `needs_review`; the confirmed payment and paid obligation are untouched), or None when everything still holds.
    AMS data is only READ here, never rewritten."""
    if cur is None or cur.id != adm.from_progression_id:
        return "The student's academic position changed after the admission started; it needs manual review."
    w = await db.get(AdmissionWindow, adm.window_id)
    student = await db.get(User, adm.student_id)
    profile = await db.get(StudentProfile, adm.student_id)
    target = await db.get(ProgrammeTerm, adm.target_term_id)
    cur_term = await db.get(ProgrammeTerm, cur.term_id)
    if student is None or not student.is_active:
        return "The student account is no longer active; the admission needs manual review."
    if profile is None or w is None or profile.programme_id != w.programme_id or profile.batch_id != w.batch_id:
        return "The student's SAP profile no longer matches the admission window; the admission needs manual review."
    if student.program_id != w.programme_id:
        return "The student's AMS programme has changed since the application; the admission needs manual review."
    if target is None or target.structure_id != profile.structure_id:
        return "The target term does not belong to the student's programme structure; the admission needs manual review."
    if cur_term is None or cur_term.structure_id != profile.structure_id:
        return "The student's current term is not part of their programme structure; the admission needs manual review."
    if target.sequence_no <= cur_term.sequence_no:
        return ("The target term is not after the student's current term, so ordinary admission confirmation cannot apply "
                "(it would move the student backwards or leave them in place); the admission needs manual review.")
    return None


async def apply(db: AsyncSession, student: User, window_id) -> SemesterAdmission:
    """An ELIGIBLE student applies in an OPEN window. Everything is re-validated here; the client supplies only the window id."""
    w = await windows.get(db, window_id)
    if w.status != "open":
        raise HTTPException(409, "This admission window is not open.")
    elig = (await db.execute(select(AdmissionEligibility).where(AdmissionEligibility.window_id == w.id, AdmissionEligibility.student_id == student.id))).scalar_one_or_none()
    if not elig or elig.state != "eligible":
        raise HTTPException(403, "You have not been confirmed as eligible for this admission window.")
    profile = await db.get(StudentProfile, student.id)
    if not profile or profile.batch_id != w.batch_id or profile.programme_id != w.programme_id or student.program_id != w.programme_id:
        raise HTTPException(409, "Your programme and batch do not match this admission window. Please contact the administrator.")
    target = await db.get(ProgrammeTerm, w.target_term_id)
    if target is None or target.structure_id != profile.structure_id:
        raise HTTPException(409, "Your programme structure does not match this admission window's target semester. Please contact the administrator.")
    cur = await progression.get_current(db, student.id)
    if cur is None:
        raise HTTPException(409, "You have no current academic position recorded yet.")
    if await db.scalar(select(SemesterAdmission.id).where(SemesterAdmission.student_id == student.id, SemesterAdmission.window_id == w.id)):
        raise HTTPException(409, "You have already applied in this admission window.")
    adm = SemesterAdmission(student_id=student.id, window_id=w.id, target_term_id=w.target_term_id, calendar_id=w.calendar_id,
                            from_progression_id=cur.id, status="applied")
    db.add(adm)
    await db.flush()
    tpl = await clearance.resolve_template(db, w.id)
    db.add(ClearanceCase(admission_id=adm.id, template_id=tpl.id if tpl else None, status="not_submitted"))
    await db.flush()
    audit(db, student, "admission.apply", "admission", adm.id, new={"window_id": w.id, "target_term_id": w.target_term_id}, actor_kind="STUDENT")
    return adm


async def confirm(db: AsyncSession, admin, admission_id) -> tuple[SemesterAdmission, bool, Optional[str]]:
    """The administrator's final confirmation. Returns (admission, already_completed, needs_review_reason).
    Re-checks inside the transaction: eligibility, latest clearance approval, the confirmed payment for the full obligation, and that
    the student's progression is still where the admission started (otherwise the admission becomes `needs_review`, nothing advances).
    Idempotent: repeating it on a completed admission changes nothing."""
    first = await get(db, admission_id)
    if first.status == "completed":
        return first, True, None
    ob = (await db.execute(select(FeeObligation).where(FeeObligation.admission_id == admission_id, FeeObligation.status != "cancelled").with_for_update())).scalar_one_or_none()
    adm = await get(db, admission_id, lock=True)
    if adm.status == "completed":
        return adm, True, None
    if adm.status not in ("awaiting_confirmation", "needs_review"):
        raise HTTPException(409, f"The admission is not awaiting confirmation (status: {adm.status}).")
    elig = (await db.execute(select(AdmissionEligibility).where(AdmissionEligibility.window_id == adm.window_id, AdmissionEligibility.student_id == adm.student_id))).scalar_one_or_none()
    if not elig or elig.state != "eligible":
        raise HTTPException(409, "The student is no longer confirmed as eligible.")
    if not await clearance.is_approved(db, adm.id):
        raise HTTPException(409, "The latest clearance submission is not approved.")
    pay = await confirmed_payment(db, adm.id)
    if ob is None or ob.status != "paid" or pay is None or pay.amount != ob.total_amount or pay.currency != ob.currency:
        raise HTTPException(409, "There is no administrator-confirmed payment for the full amount.")
    cur = await progression.get_current(db, adm.student_id, lock=True)
    reason = await stale_state_reason(db, adm, cur)
    if reason:
        adm.status, adm.decision_remark = "needs_review", reason
        await db.flush()
        audit(db, admin, "admission.needs_review", "admission", adm.id, new={"status": "needs_review"}, meta={"reason": reason})
        return adm, False, reason
    new_prog = await progression.change_progression(
        db, student_id=adm.student_id, term_id=adm.target_term_id, cause="admission", actor_id=admin.id, admission_id=adm.id)
    adm.completed_progression_id, adm.confirmed_by, adm.confirmed_at, adm.status, adm.decision_remark = new_prog.id, admin.id, now(), "completed", None
    await db.flush()
    audit(db, admin, "admission.confirm", "admission", adm.id, new={"status": "completed", "progression_id": new_prog.id})
    student = await db.get(User, adm.student_id)
    if student and student.email:
        enqueue_email(db, student.email, "Your semester admission is confirmed",
                      "Your semester admission has been confirmed by the SAP administrator. Please sign in to the SAP portal for details.")
    return adm, False, None


async def close(db: AsyncSession, admin, admission_id, kind: str, remark: Optional[str]) -> SemesterAdmission:
    """Administrator REJECTS (`reject`) or CANCELS (`cancel`) an admission; a remark is mandatory. A confirmed payment and its paid
    obligation are preserved either way (any refund is a separate, later workflow). Cancelling is refused once a payment was confirmed."""
    from app.core.sap import payments
    remark = need_remark(remark, "A remark")
    if kind not in ("reject", "cancel"):
        raise HTTPException(422, "Unknown action.")
    first = await get(db, admission_id)
    ob = (await db.execute(select(FeeObligation).where(FeeObligation.admission_id == first.id, FeeObligation.status != "cancelled").with_for_update())).scalar_one_or_none()
    adm = await get(db, admission_id, lock=True)
    if adm.status in ADMISSION_TERMINAL:
        raise HTTPException(409, f"The admission is already {adm.status}.")
    if kind == "cancel" and await confirmed_payment(db, adm.id):
        raise HTTPException(409, "A confirmed payment exists; reject the admission instead (refunds are handled separately).")
    if ob is not None:
        # Once the obligation is PAID, a payment still in review is a duplicate (money for an already-paid fee) that only AVFU's pending
        # refund workflow can settle; it must not make the admission impossible to close.
        blocking = tuple(x for x in _OPEN_UNRESOLVED if not (ob.status == "paid" and x == "needs_review"))
        unresolved = (await db.execute(select(Payment.id).where(Payment.obligation_id == ob.id, Payment.status.in_(blocking)))).first()
        if unresolved:
            raise HTTPException(409, "A payment is in progress or awaiting review; resolve it before closing the admission.")
        await payments.system_cancel_open(db, ob.id, f"Admission {kind}ed by the administrator.")
    adm.status = "rejected" if kind == "reject" else "cancelled"
    adm.rejected_by, adm.rejected_at, adm.decision_remark = admin.id, now(), remark
    await db.flush()
    audit(db, admin, f"admission.{kind}", "admission", adm.id, new={"status": adm.status}, meta={"remark": remark})
    return adm


async def reopen(db: AsyncSession, admin, admission_id, remark: Optional[str]) -> SemesterAdmission:
    """SAP Administrator REOPENS a rejected admission (mandatory remark). The SAME admission returns to the status implied by its clearance and
    confirmed payment; nothing is deleted or recreated, the obligation and every payment/clearance record are reused as they are, and the
    original rejection is kept (audit log + the reopening record's snapshot). Everything is re-validated inside the transaction and the
    admission window must still be OPEN (locked for the duration) - a closed window is never bypassed (409). Concurrent reopenings are serialised by the row locks;
    the loser sees the admission is no longer rejected. The database guard (0060) refuses any `rejected` -> other change without the record."""
    remark = need_remark(remark, "A remark")
    first = await get(db, admission_id)
    # LOCK ORDER: window -> obligation -> admission -> progression. The window is locked FIRST (its id is immutable, so it can be read from the
    # unlocked copy) so that a concurrent `windows.close_window` is serialised with this reopening: either the window closes first and this
    # is refused, or the reopening commits first and the close follows. Deadlock-free because every other window-lock holder (`open_window`,
    # `close_window`, `set_eligibility`) takes no obligation, admission, payment or progression lock afterwards.
    w = await windows.get(db, first.window_id, lock=True)
    ob = (await db.execute(select(FeeObligation).where(FeeObligation.admission_id == first.id, FeeObligation.status != "cancelled").with_for_update())).scalar_one_or_none()
    adm = await get(db, admission_id, lock=True)
    if adm.status != "rejected":
        raise HTTPException(409, f"Only a rejected admission can be reopened (status: {adm.status}).")
    if w.status != "open":
        raise HTTPException(409, f"The admission window is {w.status}; a rejected admission cannot be reopened outside an open window. "
                                 "Reopen the window first, if that is intended.")
    elig = (await db.execute(select(AdmissionEligibility).where(AdmissionEligibility.window_id == adm.window_id, AdmissionEligibility.student_id == adm.student_id))).scalar_one_or_none()
    if not elig or elig.state != "eligible":
        raise HTTPException(409, "The student is no longer confirmed as eligible for this window.")
    cur = await progression.get_current(db, adm.student_id, lock=True)
    reason = await stale_state_reason(db, adm, cur)
    if reason:
        raise HTTPException(409, f"The admission cannot be reopened: {reason}")
    if ob is not None and ob.status not in ("issued", "paid"):
        raise HTTPException(409, "The admission's fee obligation is not in a usable state.")
    new_status, _paid = await projected_status(db, adm)
    seq = adm.reopen_count + 1
    db.add(AdmissionReopening(admission_id=adm.id, seq=seq, reopened_by=admin.id, remark=remark, previous_status="rejected", new_status=new_status,
                              rejected_by=adm.rejected_by, rejected_at=adm.rejected_at, rejection_remark=adm.decision_remark))
    await db.flush()
    adm.status, adm.reopen_count = new_status, seq
    adm.rejected_by, adm.rejected_at, adm.decision_remark = None, None, None       # the rejection itself lives on in the reopening record + audit log
    await db.flush()
    audit(db, admin, "admission.reopen", "admission", adm.id, old={"status": "rejected"}, new={"status": new_status, "reopen_count": seq}, meta={"remark": remark})
    return adm
