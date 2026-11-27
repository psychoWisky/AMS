"""Finance & Accounts requests: the two decisions AVFU reserved to Finance.

  * `reopen_clearance`   - before a SAP Administrator reopens a REJECTED admission that has a paid payment (every reopening, fresh each time);
  * `expiry_confirmation` - before a SAP Administrator manually expires an UNRESOLVED online payment the gateway could not settle;
  * `cancellation_confirmation` - before a SAP Administrator manually CANCELS an unresolved online payment (same binding and single-use rules).

Lifecycle: SAP Administrator raises the request (mandatory remark) -> Finance & Accounts reviews the details and explicitly APPROVES or REJECTS
(the decision, its actor and time are written once and are immutable) -> the SAP Administrator's action CONSUMES the approved request, exactly once.

BINDING: each request stores a snapshot (`bound`) of the exact state it concerns. The approval can only be consumed while the CURRENT state still
equals that snapshot - if the payment (a gateway answer, a callback, a status change) or the admission/refund changed after Finance looked, the
approval is STALE and refused; a new request is needed. A clearance is bound to the specific rejection and the reopening sequence, so a clearance
for one reopening can never serve another. DATABASE ENFORCEMENT (migration 0064): one open request per subject (partial unique indexes), actors'
roles, immutability, strict transitions, and the admission / payment-history guards that REQUIRE a consumed clearance / confirmation.

Lock order: ... obligation -> admission -> finance request (reopening); payment -> finance request (manual expiry)."""
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.sap.common import need_remark, now
from app.core.sap.sap_audit import audit
from app.models.sap import (
    FeeObligation, FinanceRequest, GatewayVerification, Payment, PaymentEvent, Refund, SemesterAdmission,
)

_IN_FLIGHT = ("created", "initiated", "pending")
KINDS = ("reopen_clearance", "expiry_confirmation", "cancellation_confirmation")
_PAYMENT_KINDS = {"expire": "expiry_confirmation", "cancel": "cancellation_confirmation"}


# ── snapshots (what a request is bound to) ─────────────────────────────────────────────────────────────────────────────

async def subject_payment(db: AsyncSession, admission_id) -> Optional[Payment]:
    """The admission's most recent CONFIRMED payment on a `paid` or `refunded` obligation - the payment Finance clears."""
    return (await db.execute(
        select(Payment).join(FeeObligation, FeeObligation.id == Payment.obligation_id)
        .where(FeeObligation.admission_id == admission_id, FeeObligation.status.in_(("paid", "refunded")), Payment.status == "confirmed")
        .order_by(FeeObligation.created_at.desc()).limit(1)
    )).scalar_one_or_none()


async def clearance_snapshot(db: AsyncSession, adm: SemesterAdmission, payment: Payment) -> dict:
    ob = await db.get(FeeObligation, payment.obligation_id)
    await db.refresh(ob)
    refund = (await db.execute(select(Refund).where(Refund.payment_id == payment.id).order_by(Refund.created_at.desc()).limit(1))).scalar_one_or_none()
    live = (await db.execute(select(FeeObligation.id, FeeObligation.status).where(
        FeeObligation.admission_id == adm.id, FeeObligation.status.notin_(("cancelled", "refunded"))))).first()
    return {
        "payment_id": str(payment.id), "payment_status": payment.status, "obligation_id": str(ob.id), "obligation_status": ob.status,
        "refund_id": str(refund.id) if refund else None, "refund_status": refund.status if refund else None,
        "live_obligation_id": str(live[0]) if live else None, "live_obligation_status": live[1] if live else None,
        "admission_status": adm.status, "rejected_at": adm.rejected_at.isoformat() if adm.rejected_at else None, "reopen_count": adm.reopen_count,
    }


async def expiry_snapshot(db: AsyncSession, p: Payment) -> dict:
    v = (await db.execute(select(func.count()).select_from(GatewayVerification).where(GatewayVerification.payment_id == p.id))).scalar_one()
    e = (await db.execute(select(func.count()).select_from(PaymentEvent).where(PaymentEvent.payment_id == p.id))).scalar_one()
    return {"payment_id": str(p.id), "in_flight": p.status in _IN_FLIGHT, "verifications": v, "events": e}


def same(bound: dict, fresh: dict) -> bool:
    return {k: bound.get(k) for k in fresh} == fresh and set(bound) == set(fresh)


# ── requests ───────────────────────────────────────────────────────────────────────────────────────────────────────────

async def _open_request(db: AsyncSession, kind: str, *, admission_id=None, payment_id=None) -> Optional[FinanceRequest]:
    kinds = ("reopen_clearance",) if kind == "reopen_clearance" else ("expiry_confirmation", "cancellation_confirmation")     # one open payment request of either kind
    q = select(FinanceRequest).where(FinanceRequest.kind.in_(kinds), FinanceRequest.status.in_(("pending", "approved"))).with_for_update()
    q = q.where(FinanceRequest.admission_id == admission_id) if kind == "reopen_clearance" else q.where(FinanceRequest.payment_id == payment_id)
    return (await db.execute(q)).scalar_one_or_none()


async def create_request(db: AsyncSession, admin, *, kind: str, remark: Optional[str], payment_id=None, admission_id=None) -> FinanceRequest:
    """SAP Administrator raises a request (mandatory remark). One open request per subject; an approved request whose state has since changed is
    superseded (withdrawn) by the new one."""
    remark = need_remark(remark, "A remark")
    if kind not in KINDS:
        raise HTTPException(422, "Unknown Finance request kind.")
    if kind == "reopen_clearance":
        if admission_id is None:
            raise HTTPException(422, "An admission is required.")
        ob_lock = select(FeeObligation.id).where(FeeObligation.admission_id == admission_id).with_for_update()      # obligation -> admission lock order
        await db.execute(ob_lock)
        adm = (await db.execute(select(SemesterAdmission).where(SemesterAdmission.id == admission_id).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        if adm is None:
            raise HTTPException(404, "Admission not found.")
        if adm.status != "rejected":
            raise HTTPException(409, f"A reopening clearance is requested for a rejected admission (status: {adm.status}).")
        pay = await subject_payment(db, admission_id)
        if pay is None:
            raise HTTPException(409, "This admission has no paid payment, so no Finance & Accounts clearance is needed to reopen it.")
        bound = await clearance_snapshot(db, adm, pay)
        subject = {"admission_id": admission_id, "payment_id": pay.id}
        fresh = bound
    else:
        if payment_id is None:
            raise HTTPException(422, "A payment is required.")
        pay = (await db.execute(select(Payment).where(Payment.id == payment_id).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        if pay is None:
            raise HTTPException(404, "Payment not found.")
        if pay.method != "online" or pay.status not in _IN_FLIGHT:
            raise HTTPException(409, "An expiry or cancellation confirmation concerns an unresolved online payment (created, initiated or pending).")
        bound = await expiry_snapshot(db, pay)
        subject = {"admission_id": None, "payment_id": pay.id}
        fresh = bound
    existing = await _open_request(db, kind, admission_id=admission_id, payment_id=subject["payment_id"])
    if existing is not None:
        if existing.status == "pending":
            raise HTTPException(409, "A request for this is already waiting for Finance & Accounts.")
        if same(existing.bound, fresh):
            raise HTTPException(409, "Finance & Accounts has already approved this; use that approval.")
        existing.status = "withdrawn"                                  # approved, but the state changed since: superseded
        await db.flush()
        audit(db, admin, "finance_request.supersede", "finance_request", existing.id, new={"reason": "state changed after approval"})
    req = FinanceRequest(kind=kind, payment_id=subject["payment_id"], admission_id=subject["admission_id"], requested_by=admin.id, request_remark=remark, bound=bound, status="pending")
    db.add(req)
    await db.flush()
    audit(db, admin, "finance_request.create", "finance_request", req.id, new={"kind": kind, "payment_id": subject["payment_id"], "admission_id": subject["admission_id"]}, meta={"remark": remark})
    return req


async def withdraw(db: AsyncSession, admin, request_id, remark: Optional[str]) -> FinanceRequest:
    remark = need_remark(remark, "A remark")
    req = await _locked(db, request_id)
    if req.status not in ("pending", "approved"):
        raise HTTPException(409, f"This request is already {req.status}.")
    req.status = "withdrawn"
    await db.flush()
    audit(db, admin, "finance_request.withdraw", "finance_request", req.id, new={"status": "withdrawn"}, meta={"remark": remark})
    return req


async def _locked(db: AsyncSession, request_id) -> FinanceRequest:
    req = (await db.execute(select(FinanceRequest).where(FinanceRequest.id == request_id).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if req is None:
        raise HTTPException(404, "Finance request not found.")
    return req


async def _fresh_for(db: AsyncSession, req: FinanceRequest) -> dict:
    if req.kind == "reopen_clearance":
        adm = (await db.execute(select(SemesterAdmission).where(SemesterAdmission.id == req.admission_id).execution_options(populate_existing=True))).scalar_one()
        pay = await subject_payment(db, req.admission_id)
        return await clearance_snapshot(db, adm, pay) if pay is not None else {}
    pay = (await db.execute(select(Payment).where(Payment.id == req.payment_id).execution_options(populate_existing=True))).scalar_one()
    return await expiry_snapshot(db, pay)


async def decide(db: AsyncSession, finance, request_id, decision: str, remark: Optional[str]) -> FinanceRequest:
    """Finance & Accounts explicitly APPROVES or REJECTS a pending request. Approving a request whose subject has already changed is refused (the
    approval could never be used). The remark is optional here: whether Finance must always give one is an open AVFU decision."""
    if decision not in ("approve", "reject"):
        raise HTTPException(422, "Decision must be approve or reject.")
    req = await _locked(db, request_id)
    if req.status != "pending":
        raise HTTPException(409, f"This request is no longer pending (status: {req.status}).")
    if decision == "approve" and not same(req.bound, await _fresh_for(db, req)):
        raise HTTPException(409, "The payment or admission changed after this request was raised, so it cannot be approved. Ask the SAP Administrator to raise a new request.")
    req.status = "approved" if decision == "approve" else "rejected"
    req.decision = "approved" if decision == "approve" else "rejected"
    req.decided_by, req.decided_at, req.decision_remark = finance.id, now(), (remark or "").strip() or None
    await db.flush()
    audit(db, finance, "finance_request.decide", "finance_request", req.id, new={"decision": req.decision, "kind": req.kind, "payment_id": req.payment_id, "admission_id": req.admission_id},
          meta={"remark": req.decision_remark})
    return req


def _refuse_unusable(req: FinanceRequest) -> None:
    msgs = {"pending": "Finance & Accounts has not decided this request yet.", "rejected": "Finance & Accounts rejected this request.",
            "consumed": "This Finance approval has already been used.", "withdrawn": "This request was withdrawn."}
    if req.status != "approved":
        raise HTTPException(409, msgs.get(req.status, "This request is not approved."))


async def consume_close(db: AsyncSession, admin, payment: Payment, request_id, action: str) -> FinanceRequest:
    """Consume an APPROVED confirmation for THIS payment and exactly this action ('expire' / 'cancel'); the caller holds the payment lock and moves
    the payment in the SAME transaction (the database guard `sap_payment_close_guard` checks that). 409 when it concerns another payment or the other
    action, is not approved, was already used, or is STALE (the payment changed since Finance approved). `consumed_at` is the DATABASE's transaction
    time, which is what lets the payment-row trigger prove the consumption happened in this very transaction."""
    kind = _PAYMENT_KINDS[action]
    req = await _locked(db, request_id)
    if req.kind != kind or req.payment_id != payment.id:
        raise HTTPException(409, "That Finance confirmation does not concern this payment and action.")
    _refuse_unusable(req)
    if not same(req.bound, await expiry_snapshot(db, payment)):
        raise HTTPException(409, "The payment changed after Finance & Accounts confirmed, so the confirmation is stale. Raise a new request.")
    req.status, req.consumed_at, req.consumed_by = "consumed", func.now(), admin.id
    req.consumed_ref = f"payment:{payment.id}:{'expired' if action == 'expire' else 'cancelled'}"
    await db.flush()
    audit(db, admin, "finance_request.consume", "finance_request", req.id, new={"kind": req.kind, "payment_id": payment.id})
    return req


async def consume_clearance(db: AsyncSession, admin, adm: SemesterAdmission, seq: int) -> FinanceRequest:
    """Consume the admission's APPROVED clearance for the reopening number `seq` (caller holds the obligation and admission locks). Stale or
    missing clearance -> 409. A clearance is single-use: every reopening needs a fresh one."""
    req = (await db.execute(select(FinanceRequest).where(FinanceRequest.kind == "reopen_clearance", FinanceRequest.admission_id == adm.id)
                            .order_by(FinanceRequest.requested_at.desc()).limit(1).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if req is None:
        raise HTTPException(409, "Reopening an admission with a paid payment needs Finance & Accounts' clearance. Raise a clearance request first.")
    _refuse_unusable(req)
    if not same(req.bound, await _fresh_for(db, req)):
        raise HTTPException(409, "The payment, refund or admission changed after Finance & Accounts cleared it, so the clearance is stale. Raise a new request.")
    req.status, req.consumed_at, req.consumed_by, req.reopen_seq = "consumed", now(), admin.id, seq
    req.consumed_ref = f"reopening:{adm.id}:{seq}"
    await db.flush()
    audit(db, admin, "finance_request.consume", "finance_request", req.id, new={"kind": req.kind, "admission_id": adm.id, "reopen_seq": seq})
    return req
