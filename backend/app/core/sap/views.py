"""Read-side serialisation shared by the SAP Administrator and Finance & Accounts APIs (Phase 4). Pure reads: nothing here changes any record.
Finance sees ONLY what these helpers expose - payment, refund and Finance-request information - never admission management data."""
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.sap import (
    AdmissionReopening, Batch, ClearanceCase, FeeObligation, FeeObligationLine, FinanceRequest, StudentProfile, GatewayAttempt, GatewayVerification, Payment, PaymentConfirmation, PaymentStatusHistory, ProgrammeTerm, Refund, RefundHistory,
    SemesterAdmission,
)
from app.models.user import Program, User


def iso(dt):
    return dt.isoformat() if dt else None


async def person(db: AsyncSession, uid) -> dict | None:
    if uid is None:
        return None
    u = await db.get(User, uid)
    return {"id": str(u.id), "name": u.full_name, "roll": u.student_roll if u.student_roll else None} if u else None


async def latest_refund(db: AsyncSession, payment_id) -> Refund | None:
    return (await db.execute(select(Refund).where(Refund.payment_id == payment_id).order_by(Refund.created_at.desc()).limit(1))).scalar_one_or_none()


def refund_dict(r: Refund) -> dict:
    return {
        "id": str(r.id), "payment_id": str(r.payment_id), "status": r.status, "amount": str(r.amount), "currency": r.currency, "reason": r.reason,
        "merc_refund_ref_no": r.merc_refund_ref_no, "gateway": r.gateway_code, "is_simulated": r.is_simulated, "gateway_refund_id": r.gateway_refund_id,
        "gateway_refund_status": r.gateway_refund_status, "gateway_refund_date": iso(r.gateway_refund_date), "eligible_by": str(r.eligible_by),
        "eligible_at": iso(r.eligible_at), "eligible_remark": r.eligible_remark, "initiated_by": str(r.initiated_by) if r.initiated_by else None,
        "initiated_at": iso(r.initiated_at), "completed_at": iso(r.completed_at), "last_checked_at": iso(r.last_checked_at), "resolution": r.resolution,
        "resolution_remark": r.resolution_remark, "resolved_at": iso(r.resolved_at), "created_at": iso(r.created_at),
    }


async def refund_detail(db: AsyncSession, r: Refund) -> dict:
    d = refund_dict(r)
    d["history"] = [{"from": h.from_status, "to": h.to_status, "actor_type": h.actor_type, "actor_id": str(h.actor_id) if h.actor_id else None, "reason": h.reason, "at": iso(h.at)}
                    for h in (await db.execute(select(RefundHistory).where(RefundHistory.refund_id == r.id).order_by(RefundHistory.seq))).scalars().all()]
    d["payment"] = await payment_brief(db, await db.get(Payment, r.payment_id))
    return d


async def payment_brief(db: AsyncSession, p: Payment) -> dict:
    ob = await db.get(FeeObligation, p.obligation_id)
    adm = await db.get(SemesterAdmission, ob.admission_id) if ob else None
    rf = await latest_refund(db, p.id)
    return {
        "id": str(p.id), "ref": p.merchant_order_ref, "method": p.method, "status": p.status, "amount": str(p.amount), "currency": p.currency,
        "gateway": p.gateway_code, "is_simulated": p.is_simulated, "student": await person(db, p.student_id), "created_at": iso(p.created_at),
        "expires_at": iso(p.expires_at), "verified_at": iso(p.verified_at), "confirmed_at": iso(p.confirmed_at), "gateway_txn_ref": p.gateway_txn_ref,
        "gateway_txn_date": iso(p.gateway_txn_date), "gateway_order_ref": p.gateway_order_ref, "review_reason": p.review_reason,
        "gateway_conclusive": p.gateway_conclusive, "gateway_last_status": p.gateway_last_status, "gateway_last_checked_at": iso(p.gateway_last_checked_at),
        "obligation": {"id": str(ob.id), "status": ob.status, "total": str(ob.total_amount)} if ob else None,
        "admission": {"id": str(adm.id), "status": adm.status} if adm else None,
        "refund": {"id": str(rf.id), "status": rf.status, "amount": str(rf.amount)} if rf else None,
    }


async def payment_detail_for_finance(db: AsyncSession, p: Payment) -> dict:
    """What Finance & Accounts may see of one payment: its own facts, history, gateway verification summary and attempts, confirmation, refunds and
    Finance requests. No offline evidence files, no clearance forms, no admission management data."""
    d = await payment_brief(db, p)
    d["history"] = [{"from": h.from_status, "to": h.to_status, "actor_type": h.actor_type, "reason": h.reason, "at": iso(h.at)}
                    for h in (await db.execute(select(PaymentStatusHistory).where(PaymentStatusHistory.payment_id == p.id).order_by(PaymentStatusHistory.seq))).scalars().all()]
    d["verifications"] = [{"status_query_status": v.status_query_status, "gateway_amount": str(v.gateway_amount) if v.gateway_amount is not None else None,
                           "gateway_currency": v.gateway_currency, "outcome": v.outcome, "verified_at": iso(v.verified_at)}
                          for v in (await db.execute(select(GatewayVerification).where(GatewayVerification.payment_id == p.id).order_by(GatewayVerification.verified_at))).scalars().all()]
    d["gateway_attempts"] = [{"kind": a.kind, "outcome": a.outcome, "tries": a.tries, "source": a.source, "at": iso(a.attempted_at)}
                             for a in (await db.execute(select(GatewayAttempt).where(GatewayAttempt.payment_id == p.id).order_by(GatewayAttempt.attempted_at.desc()).limit(30))).scalars().all()]
    conf = (await db.execute(select(PaymentConfirmation).where(PaymentConfirmation.payment_id == p.id))).scalar_one_or_none()
    d["confirmation"] = {"basis": conf.basis, "confirmed_at": iso(conf.confirmed_at)} if conf else None
    d["refunds"] = [refund_dict(r) for r in (await db.execute(select(Refund).where(Refund.payment_id == p.id).order_by(Refund.created_at))).scalars().all()]
    d["finance_requests"] = [await request_dict(db, fr) for fr in (await db.execute(select(FinanceRequest).where(FinanceRequest.payment_id == p.id).order_by(FinanceRequest.requested_at))).scalars().all()]
    return d


async def request_dict(db: AsyncSession, fr: FinanceRequest, with_subject: bool = False) -> dict:
    d = {
        "id": str(fr.id), "kind": fr.kind, "status": fr.status, "payment_id": str(fr.payment_id), "admission_id": str(fr.admission_id) if fr.admission_id else None,
        "requested_by": await person(db, fr.requested_by), "requested_at": iso(fr.requested_at), "request_remark": fr.request_remark, "decision": fr.decision,
        "decided_by": await person(db, fr.decided_by), "decided_at": iso(fr.decided_at), "decision_remark": fr.decision_remark, "consumed_at": iso(fr.consumed_at),
        "consumed_ref": fr.consumed_ref, "reopen_seq": fr.reopen_seq, "bound": fr.bound,
    }
    if with_subject:
        d["payment"] = await payment_brief(db, await db.get(Payment, fr.payment_id))
        if fr.admission_id:
            a = await db.get(SemesterAdmission, fr.admission_id)
            t = await db.get(ProgrammeTerm, a.target_term_id) if a else None
            prof = await db.get(StudentProfile, a.student_id) if a else None
            prog = await db.get(Program, prof.programme_id) if prof else None
            batch = await db.get(Batch, prof.batch_id) if prof else None
            case = (await db.execute(select(ClearanceCase.status).where(ClearanceCase.admission_id == a.id))).scalar_one_or_none() if a else None
            d["admission"] = {"id": str(a.id), "status": a.status, "target_term": t.label if t else None, "rejected_at": iso(a.rejected_at), "rejection_remark": a.decision_remark,
                              "reopen_count": a.reopen_count, "student": await person(db, a.student_id), "programme": prog.name if prog else None,
                              "batch": batch.name if batch else None, "clearance_status": case} if a else None
    return d


async def request_context(db: AsyncSession, fr: FinanceRequest) -> dict:
    """What Finance additionally needs to decide: the fee lines of the paid obligation, the admission's reopening history and the earlier Finance
    requests for the same subject. Metadata only - never clearance files or evidence."""
    pay = await db.get(Payment, fr.payment_id)
    ob = await db.get(FeeObligation, pay.obligation_id) if pay else None
    lines = (await db.execute(select(FeeObligationLine).where(FeeObligationLine.obligation_id == ob.id).order_by(FeeObligationLine.sort_order))).scalars().all() if ob else []
    reopenings, prior_q = [], select(FinanceRequest).where(FinanceRequest.id != fr.id).order_by(FinanceRequest.requested_at)
    if fr.admission_id:
        reopenings = [{"seq": r.seq, "reopened_at": iso(r.reopened_at), "remark": r.remark, "rejected_at": iso(r.rejected_at), "rejection_remark": r.rejection_remark}
                      for r in (await db.execute(select(AdmissionReopening).where(AdmissionReopening.admission_id == fr.admission_id).order_by(AdmissionReopening.seq))).scalars().all()]
        prior_q = prior_q.where(FinanceRequest.admission_id == fr.admission_id)
    else:
        prior_q = prior_q.where(FinanceRequest.payment_id == fr.payment_id)
    prior = [{"id": str(r.id), "kind": r.kind, "status": r.status, "requested_at": iso(r.requested_at), "request_remark": r.request_remark, "decision": r.decision,
              "decision_remark": r.decision_remark, "decided_at": iso(r.decided_at)} for r in (await db.execute(prior_q)).scalars().all()]
    return {"fee_lines": [{"code": l.component_code, "name": l.component_name, "amount": str(l.amount)} for l in lines], "reopenings": reopenings, "prior_requests": prior}
