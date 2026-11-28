"""SAP Administrator: fee components/structures, obligations and PAYMENTS (online confirmation, offline verify-and-confirm, review).

Online: gateway verification is automatic and server-side, but only THIS administrator action (`/payments/{id}/confirm`) confirms the
payment. Offline: `/payments/{id}/offline-review` verifies the proof against institutional records AND confirms in one action.
Every route requires a SAP-scoped SAP Administrator session."""
from datetime import date, timedelta
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.dependencies import require_sap_admin
from app.core.sap import evidence, fees, finance_requests, heartbeat, obligations, payments, reconciliation, refunds, verification, views
from app.core.sap.common import now, sap_txn
from app.db.base import get_db
from app.models.audit import AuditLog
from app.models.sap import (
    DUPLICATE_REVIEW_REASONS, AdmissionWindow, Batch, ClearanceCase, FeeComponent, FeeObligation, FeeStructure, GatewayAttempt, GatewayVerification, Payment, PaymentConfirmation,
    FinanceRequest, PaymentEvent, PaymentStatusHistory, ReconciliationFinding, ReconciliationRun, Refund, SemesterAdmission,
)
from app.models.user import User

router = APIRouter(prefix="/sap/admin", tags=["SAP Admin - fees and payments"])


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ComponentCreate(_In):
    code: str
    name: str


class ComponentActive(_In):
    is_active: bool


class LineIn(_In):
    component_id: UUID
    amount: str


class FeeStructureCreate(_In):
    programme_id: UUID
    calendar_id: UUID
    term_id: UUID
    batch_id: Optional[UUID] = None
    effective_from: Optional[date] = None
    effective_to: Optional[date] = None
    lines: List[LineIn] = Field(min_length=1)


class LinesReplace(_In):
    lines: List[LineIn] = Field(min_length=1)


class ConfirmBody(_In):
    remark: Optional[str] = None


class OfflineReview(_In):
    decision: str
    remark: Optional[str] = None
    verified_against_records: bool = False


class ResolveBody(_In):
    decision: str                  # note | reinstate | fail | cancel (a duplicate payment accepts only `note`)
    remark: Optional[str] = None   # mandatory (enforced in the service)


class CloseBody(_In):
    action: str                    # "expire" | "cancel"
    remark: str                    # mandatory (enforced again in the service)
    finance_request_id: Optional[UUID] = None   # REQUIRED to expire an unresolved online payment: the approved Finance & Accounts confirmation


class RefundDecisionBody(_In):
    decision: str                  # eligible | ineligible
    remark: str                    # mandatory
    reason: Optional[str] = None   # admission_rejected | duplicate_payment | late_success | other (derived from the payment when omitted)


class RemarkBody(_In):
    remark: str


class FinanceRequestBody(_In):
    kind: str                      # reopen_clearance | expiry_confirmation | cancellation_confirmation
    remark: str                    # mandatory
    payment_id: Optional[UUID] = None     # expiry_confirmation | cancellation_confirmation
    admission_id: Optional[UUID] = None   # reopen_clearance


def _iso(dt):
    return dt.isoformat() if dt else None


# ── fee components and structures ───────────────────────────────────────────────────────────────────────────────────────

@router.get("/fee-components")
async def list_components(db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    return [{"id": str(c.id), "code": c.code, "name": c.name, "is_active": c.is_active} for c in (await db.execute(select(FeeComponent).order_by(FeeComponent.code))).scalars().all()]


@router.post("/fee-components", status_code=201)
async def create_component(body: ComponentCreate, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        c = await fees.create_component(db, user, body.code, body.name)
        await db.commit()
    return {"id": str(c.id), "code": c.code, "name": c.name, "is_active": c.is_active}


@router.patch("/fee-components/{component_id}")
async def set_component_active(component_id: UUID, body: ComponentActive, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        c = await fees.set_component_active(db, user, component_id, body.is_active)
        await db.commit()
    return {"id": str(c.id), "code": c.code, "is_active": c.is_active}


async def _fee_structure_dict(db: AsyncSession, s: FeeStructure) -> dict:
    lines = await fees.lines_of(db, s.id)
    return {"id": str(s.id), "programme_id": str(s.programme_id), "calendar_id": str(s.calendar_id), "term_id": str(s.term_id), "batch_id": str(s.batch_id) if s.batch_id else None,
            "version": s.version, "status": s.status, "currency": s.currency, "effective_from": s.effective_from.isoformat() if s.effective_from else None,
            "effective_to": s.effective_to.isoformat() if s.effective_to else None, "activated_at": _iso(s.activated_at),
            "lines": [{"component_id": str(c.id), "code": c.code, "name": c.name, "amount": str(ln.amount)} for ln, c in lines],
            "total": str(sum((ln.amount for ln, _c in lines), 0))}


@router.get("/fee-structures")
async def list_fee_structures(programme_id: Optional[UUID] = None, status: Optional[str] = None, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    q = select(FeeStructure).order_by(FeeStructure.created_at.desc())
    if programme_id:
        q = q.where(FeeStructure.programme_id == programme_id)
    if status:
        q = q.where(FeeStructure.status == status)
    return [await _fee_structure_dict(db, s) for s in (await db.execute(q)).scalars().all()]


@router.post("/fee-structures", status_code=201)
async def create_fee_structure(body: FeeStructureCreate, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        s = await fees.create_structure(db, user, programme_id=body.programme_id, calendar_id=body.calendar_id, term_id=body.term_id, batch_id=body.batch_id,
                                        effective_from=body.effective_from, effective_to=body.effective_to, lines=[ln.model_dump() for ln in body.lines])
        await db.commit()
    return await _fee_structure_dict(db, s)


@router.get("/fee-structures/{structure_id}")
async def get_fee_structure(structure_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    return await _fee_structure_dict(db, await fees.get(db, structure_id))


@router.put("/fee-structures/{structure_id}/lines")
async def replace_fee_lines(structure_id: UUID, body: LinesReplace, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        s = await fees.replace_lines(db, user, structure_id, [ln.model_dump() for ln in body.lines])
        await db.commit()
    return await _fee_structure_dict(db, s)


@router.post("/fee-structures/{structure_id}/activate")
async def activate_fee_structure(structure_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        s = await fees.activate(db, user, structure_id)
        await db.commit()
    return await _fee_structure_dict(db, s)


@router.post("/fee-structures/{structure_id}/new-version", status_code=201)
async def new_fee_version(structure_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        s = await fees.new_version(db, user, structure_id)
        await db.commit()
    return await _fee_structure_dict(db, s)


@router.post("/fee-structures/{structure_id}/retire")
async def retire_fee_structure(structure_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        s = await fees.retire(db, user, structure_id)
        await db.commit()
    return await _fee_structure_dict(db, s)


@router.get("/obligations")
async def list_obligations(status: Optional[str] = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                           db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    q = select(FeeObligation)
    if status:
        q = q.where(FeeObligation.status == status)
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = (await db.execute(q.order_by(FeeObligation.created_at.desc()).limit(limit).offset(offset))).scalars().all()
    out = []
    for o in rows:
        s = await db.get(User, o.student_id)
        out.append({"id": str(o.id), "admission_id": str(o.admission_id), "student": {"id": str(s.id), "name": s.full_name, "roll": s.student_roll} if s else None,
                    "total": str(o.total_amount), "currency": o.currency, "status": o.status, "paid_at": _iso(o.paid_at),
                    "lines": [{"code": l.component_code, "name": l.component_name, "amount": str(l.amount)} for l in await obligations.lines_of(db, o.id)]})
    return {"total": total, "items": out}


# ── payments ────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def _payment_row(db: AsyncSession, p: Payment) -> dict:
    s = await db.get(User, p.student_id)
    ob = await db.get(FeeObligation, p.obligation_id)
    latest_ev = None
    if p.method == "offline":
        vs = await evidence.versions(db, p.id)
        if vs:
            ev, _f, rv = vs[-1]
            latest_ev = {"version": ev.version_no, "reviewed": rv is not None, "decision": rv.decision if rv else None}
    rf = await views.latest_refund(db, p.id)
    return {"refund": {"id": str(rf.id), "status": rf.status} if rf else None,
            "id": str(p.id), "ref": p.merchant_order_ref, "method": p.method, "status": p.status, "amount": str(p.amount), "currency": p.currency,
            "gateway": p.gateway_code, "is_simulated": p.is_simulated, "admission_id": str(ob.admission_id) if ob else None,
            "student": {"id": str(s.id), "name": s.full_name, "roll": s.student_roll} if s else None, "created_at": _iso(p.created_at), "expires_at": _iso(p.expires_at),
            "verified_at": _iso(p.verified_at), "confirmed_at": _iso(p.confirmed_at), "latest_evidence": latest_ev,
            "review_reason": p.review_reason, "obligation_status": ob.status if ob else None,
            "is_duplicate": bool(p.status == "needs_review" and (p.review_reason in DUPLICATE_REVIEW_REASONS or (ob is not None and ob.status == "paid")))}


@router.get("/payments")
async def list_payments(status: Optional[str] = None, method: Optional[str] = None, review_reason: Optional[str] = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                        db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """`status=gateway_verified` is the online confirmation queue; `status=awaiting_offline_review` is the offline evidence queue."""
    q = select(Payment)
    if status:
        q = q.where(Payment.status == status)
    if method:
        q = q.where(Payment.method == method)
    if review_reason:
        q = q.where(Payment.review_reason == review_reason)
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = (await db.execute(q.order_by(Payment.created_at.desc()).limit(limit).offset(offset))).scalars().all()
    return {"total": total, "items": [await _payment_row(db, p) for p in rows]}


@router.get("/payments/{payment_id}")
async def payment_detail(payment_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    p = (await db.execute(select(Payment).where(Payment.id == payment_id))).scalar_one_or_none()
    if not p:
        raise HTTPException(404, "Payment not found.")
    d = await _payment_row(db, p)
    d["gateway_txn_ref"] = p.gateway_txn_ref
    ob = await db.get(FeeObligation, p.obligation_id)
    adm = await db.get(SemesterAdmission, ob.admission_id) if ob else None
    d["admission"] = {"id": str(adm.id), "status": adm.status} if adm else None
    d["history"] = [{"from": h.from_status, "to": h.to_status, "actor_type": h.actor_type, "actor_id": str(h.actor_id) if h.actor_id else None, "reason": h.reason, "at": _iso(h.at)}
                    for h in (await db.execute(select(PaymentStatusHistory).where(PaymentStatusHistory.payment_id == p.id).order_by(PaymentStatusHistory.seq))).scalars().all()]
    d["events"] = [{"id": str(e.id), "source": e.source, "kind": e.event_kind, "signature_state": e.signature_state, "outcome": e.outcome, "raw_body_sha256": e.raw_body_sha256,
                    "payload": e.sanitized_payload, "received_at": _iso(e.received_at)}
                   for e in (await db.execute(select(PaymentEvent).where(PaymentEvent.payment_id == p.id).order_by(PaymentEvent.received_at))).scalars().all()]
    d["verifications"] = [{"id": str(v.id), "signature_valid": v.signature_valid, "status_query_status": v.status_query_status, "status_query_at": _iso(v.status_query_at),
                           "gateway_txn_ref": v.gateway_txn_ref, "gateway_amount": str(v.gateway_amount) if v.gateway_amount is not None else None, "gateway_currency": v.gateway_currency,
                           "raw_response_sha256": v.raw_response_sha256, "outcome": v.outcome, "verified_at": _iso(v.verified_at)}
                          for v in (await db.execute(select(GatewayVerification).where(GatewayVerification.payment_id == p.id).order_by(GatewayVerification.verified_at))).scalars().all()]
    d["evidence"] = [{"id": str(ev.id), "version": ev.version_no, "declared_reference": ev.declared_reference, "student_note": ev.student_note, "submitted_at": _iso(ev.submitted_at),
                      "file": {"id": str(f.id), "name": f.original_filename, "size_bytes": f.size_bytes, "sha256": f.sha256},
                      "review": {"decision": rv.decision, "remark": rv.remark, "reviewed_by": str(rv.reviewed_by), "reviewed_at": _iso(rv.reviewed_at), "verified_against_records": rv.verified_against_records} if rv else None}
                     for ev, f, rv in await evidence.versions(db, p.id)]
    conf = (await db.execute(select(PaymentConfirmation).where(PaymentConfirmation.payment_id == p.id))).scalar_one_or_none()
    d["confirmation"] = {"confirmed_by": str(conf.confirmed_by), "confirmed_at": _iso(conf.confirmed_at), "basis": conf.basis, "remark": conf.remark} if conf else None
    # Gateway attempts (outcome/timing only): an outage (timeout/connection/service_error) is shown as such, never as a failed payment.
    d["gateway_attempts"] = [{"kind": a.kind, "outcome": a.outcome, "error_class": a.error_class, "status_seen": a.status_seen, "tries": a.tries, "duration_ms": a.duration_ms,
                              "source": a.source, "at": _iso(a.attempted_at)}
                             for a in (await db.execute(select(GatewayAttempt).where(GatewayAttempt.payment_id == p.id).order_by(GatewayAttempt.attempted_at.desc()).limit(50))).scalars().all()]
    # The whole story of the obligation: the original and every later payment together (duplicate-payment review).
    d["related_payments"] = [{"id": str(o.id), "ref": o.merchant_order_ref, "method": o.method, "status": o.status, "amount": str(o.amount), "created_at": _iso(o.created_at),
                              "confirmed_at": _iso(o.confirmed_at), "review_reason": o.review_reason, "this": o.id == p.id}
                             for o in (await db.execute(select(Payment).where(Payment.obligation_id == p.obligation_id).order_by(Payment.created_at))).scalars().all()]
    d["review_notes"] = [{"action": a.action.replace("sap.payment.", ""), "by": str(a.user_id) if a.user_id else None, "at": _iso(a.created_at), "remark": (a.metadata_ or {}).get("remark")}
                         for a in (await db.execute(select(AuditLog).where(AuditLog.entity_type == "payment", AuditLog.entity_id == str(p.id),
                                                                           AuditLog.action.in_(("sap.payment.review_note", "sap.payment.resolve_review")))
                                                    .order_by(AuditLog.created_at))).scalars().all()]
    d["refunds"] = [views.refund_dict(r) for r in (await db.execute(select(Refund).where(Refund.payment_id == p.id).order_by(Refund.created_at))).scalars().all()]
    d["finance_requests"] = [await views.request_dict(db, fr) for fr in (await db.execute(select(FinanceRequest).where(FinanceRequest.payment_id == p.id).order_by(FinanceRequest.requested_at))).scalars().all()]
    d["gateway_state"] = {"conclusive": p.gateway_conclusive, "last_status": p.gateway_last_status, "last_checked_at": _iso(p.gateway_last_checked_at), "next_reconcile_at": _iso(p.next_reconcile_at),
                          "txn_date": _iso(p.gateway_txn_date), "order_ref": p.gateway_order_ref}
    d["open_findings"] = [{"kind": f.kind, "first_seen_at": _iso(f.first_seen_at), "last_seen_at": _iso(f.last_seen_at), "detail": f.detail}
                          for f in (await db.execute(select(ReconciliationFinding).where(ReconciliationFinding.payment_id == p.id, ReconciliationFinding.resolved_at.is_(None)))).scalars().all()]
    return d


@router.post("/payments/{payment_id}/confirm")
async def confirm_online_payment(payment_id: UUID, body: ConfirmBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Confirm an ONLINE payment that the server has verified authoritatively (`gateway_verified`). Idempotent."""
    async with sap_txn(db):
        p, already = await payments.confirm_online(db, user, payment_id, body.remark)
        await db.commit()
    return {"payment_id": str(p.id), "status": p.status, "already_confirmed": already}


@router.post("/payments/{payment_id}/offline-review")
async def offline_review(payment_id: UUID, body: OfflineReview, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """OFFLINE: verify against institutional records AND confirm in ONE action (`confirm`), or `return` / `reject` with a mandatory remark."""
    async with sap_txn(db):
        p, already = await evidence.review(db, user, payment_id, body.decision, body.remark, body.verified_against_records)
        await db.commit()
    return {"payment_id": str(p.id), "status": p.status, "already_confirmed": already}


@router.post("/payments/{payment_id}/reverify")
async def reverify_payment(payment_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Ask the gateway for the authoritative status again (an administrator-triggered reconcile of one payment)."""
    async with sap_txn(db):
        outcome = await verification.verify_on_demand(db, payment_id, "admin", force=True)
    p = (await db.execute(select(Payment).where(Payment.id == payment_id))).scalar_one()
    return {"payment_id": str(p.id), "status": p.status, "outcome": outcome}


@router.post("/payments/{payment_id}/resolve-review")
async def resolve_review(payment_id: UUID, body: ResolveBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        p = await payments.resolve_needs_review(db, user, payment_id, body.decision, body.remark)
        await db.commit()
    return {"payment_id": str(p.id), "status": p.status}


@router.post("/payments/{payment_id}/close")
async def close_in_flight_payment(payment_id: UUID, body: CloseBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Expire or cancel an unresolved in-flight payment (mandatory remark, audited). The gateway is consulted first: a success is never discarded."""
    async with sap_txn(db):
        p = await payments.admin_close_in_flight(db, user, payment_id, body.action, body.remark, body.finance_request_id)
        await db.commit()
    return {"payment_id": str(p.id), "status": p.status}


# ── reconciliation and overview ─────────────────────────────────────────────────────────────────────────────────────────

_STATUS_ORDER = ["created", "initiated", "pending", "gateway_verified", "awaiting_evidence", "awaiting_offline_review", "needs_review", "confirmed", "failed", "cancelled", "expired", "rejected"]


@router.get("/payments-overview")
async def payments_overview(db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """One screen's worth of operational facts: counts and ages per status, what needs an administrator, reconciliation findings, the last
    reconciliation pass, recent gateway trouble and the worker's health. Read-only."""
    t = now()
    by_status = {s: {"count": 0, "oldest_at": None} for s in _STATUS_ORDER}
    for st, n, oldest in (await db.execute(select(Payment.status, func.count(), func.min(Payment.created_at)).group_by(Payment.status))).all():
        by_status[st] = {"count": n, "oldest_at": _iso(oldest)}
    overdue = (await db.execute(select(func.count()).where(Payment.method == "online", Payment.status.in_(("created", "initiated", "pending")), Payment.expires_at.is_not(None), Payment.expires_at <= t))).scalar_one()
    reasons = {r or "unspecified": n for r, n in (await db.execute(select(Payment.review_reason, func.count()).where(Payment.status == "needs_review").group_by(Payment.review_reason))).all()}
    findings = {k: n for k, n in (await db.execute(select(ReconciliationFinding.kind, func.count()).where(ReconciliationFinding.resolved_at.is_(None)).group_by(ReconciliationFinding.kind))).all()}
    last = (await db.execute(select(ReconciliationRun).order_by(ReconciliationRun.started_at.desc()).limit(1))).scalar_one_or_none()
    trouble = {o: n for o, n in (await db.execute(select(GatewayAttempt.outcome, func.count()).where(GatewayAttempt.attempted_at >= t - timedelta(hours=24), GatewayAttempt.outcome != "ok").group_by(GatewayAttempt.outcome))).all()}
    return {
        "by_status": by_status, "in_flight_past_expiry": overdue, "review_reasons": reasons, "open_findings": findings,
        "gateway_trouble_24h": trouble,
        "refunds_by_status": {s: n for s, n in (await db.execute(select(Refund.status, func.count()).group_by(Refund.status))).all()},
        "finance_requests_pending": {k: n for k, n in (await db.execute(select(FinanceRequest.kind, func.count()).where(FinanceRequest.status == "pending").group_by(FinanceRequest.kind))).all()}, "gateway_configured": settings.SAP_PAYMENT_GATEWAY or None,
        "reconciliation": {"configured": settings.sap_reconciliation_days is not None, "lookback_days": settings.sap_reconciliation_days,
                           "last_run": ({"id": str(last.id), "status": last.status, "source": last.source, "started_at": _iso(last.started_at), "finished_at": _iso(last.finished_at),
                                         "gateway_health": last.gateway_health, "counts": last.counts, "error": last.error} if last else None)},
        "worker": await heartbeat.status(db),
    }


@router.get("/dashboard")
async def dashboard(db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """The administrator's home-page figures: what is running (batches, windows), what waits for the administrator (clearances, admissions, payments) and the
    money. Read-only counts over existing rows; every figure is also reachable on its own page."""
    async def by(col, *where):
        q = select(col, func.count()).group_by(col)
        for w in where:
            q = q.where(w)
        return {k: n for k, n in (await db.execute(q)).all()}

    async def money(*where):
        q = select(Payment.currency, func.coalesce(func.sum(Payment.amount), 0)).group_by(Payment.currency)
        for w in where:
            q = q.where(w)
        return {c: str(a) for c, a in (await db.execute(q)).all()}

    pay = await by(Payment.status)
    clr = await by(ClearanceCase.status)
    refunded = {c: str(a) for c, a in (await db.execute(select(Payment.currency, func.coalesce(func.sum(Refund.amount), 0)).join(Payment, Payment.id == Refund.payment_id)
                                                        .where(Refund.status == "succeeded").group_by(Payment.currency))).all()}
    return {
        "batches": await by(Batch.status),
        "windows": await by(AdmissionWindow.status),
        "clearances": {"awaiting_review": clr.get("submitted", 0) + clr.get("resubmitted", 0), "returned_for_correction": clr.get("returned_for_correction", 0),
                       "approved": clr.get("approved", 0), "not_submitted": clr.get("not_submitted", 0)},
        "admissions": await by(SemesterAdmission.status),
        "obligations": await by(FeeObligation.status),
        "payments": pay,
        "payments_needing_attention": pay.get("gateway_verified", 0) + pay.get("awaiting_offline_review", 0) + pay.get("needs_review", 0),
        "collected": await money(Payment.status == "confirmed"),
        "refunded": refunded,
        "open_findings": (await db.execute(select(func.count()).where(ReconciliationFinding.resolved_at.is_(None)))).scalar_one(),
        "refunds": await by(Refund.status),
        "finance_requests_pending": (await db.execute(select(func.count()).where(FinanceRequest.status == "pending"))).scalar_one(),
    }


@router.get("/reconciliation/findings")
async def reconciliation_findings(kind: Optional[str] = None, include_resolved: bool = False, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                                  db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    q = select(ReconciliationFinding)
    if kind:
        q = q.where(ReconciliationFinding.kind == kind)
    if not include_resolved:
        q = q.where(ReconciliationFinding.resolved_at.is_(None))
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = (await db.execute(q.order_by(ReconciliationFinding.first_seen_at).limit(limit).offset(offset))).scalars().all()
    items = []
    for f in rows:
        p = await db.get(Payment, f.payment_id)
        items.append({"id": str(f.id), "kind": f.kind, "payment_id": str(f.payment_id), "ref": p.merchant_order_ref if p else None, "payment_status": p.status if p else None,
                      "amount": str(p.amount) if p else None, "first_seen_at": _iso(f.first_seen_at), "last_seen_at": _iso(f.last_seen_at), "resolved_at": _iso(f.resolved_at), "detail": f.detail})
    return {"total": total, "items": items}


@router.get("/reconciliation/runs")
async def reconciliation_runs(limit: int = Query(10, ge=1, le=100), db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    return [{"id": str(r.id), "status": r.status, "source": r.source, "started_at": _iso(r.started_at), "finished_at": _iso(r.finished_at), "lookback_days": r.lookback_days,
             "gateway_health": r.gateway_health, "counts": r.counts, "error": r.error}
            for r in (await db.execute(select(ReconciliationRun).order_by(ReconciliationRun.started_at.desc()).limit(limit))).scalars().all()]


@router.post("/reconciliation/run")
async def run_reconciliation_now(user: User = Depends(require_sap_admin)):
    """Run one reconciliation pass now (administrator-triggered). Read-mostly: it re-checks closed payments with the gateway and refreshes
    findings; it never credits, refunds, reverses or confirms anything. Gateway problems do not fail the request - they are in the result."""
    try:
        return await reconciliation.run_reconciliation("admin", actor_id=user.id, recheck_after=timedelta(0))
    except reconciliation.ReconciliationNotConfigured:
        raise HTTPException(503, "Reconciliation is not configured: SAP_PAYMENT_RECONCILIATION_DAYS has not been set.")


# ── refunds (SAP Administrator decides eligibility; Finance & Accounts initiates) ─────────────────────────────────────

@router.post("/payments/{payment_id}/refund-decision", status_code=201)
async def refund_decision(payment_id: UUID, body: RefundDecisionBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Decide whether a payment qualifies for a (FULL) refund, with a mandatory remark. `eligible` creates the refund and hands it to Finance &
    Accounts; `ineligible` is recorded and changes nothing. A payment that satisfies an admission qualifies only while that admission is rejected."""
    async with sap_txn(db):
        r = await refunds.decide_eligibility(db, user, payment_id, body.decision, body.remark, body.reason)
        await db.commit()
    return {"decision": body.decision, "refund": views.refund_dict(r) if r else None}


@router.get("/refunds")
async def list_refunds(status: Optional[str] = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                       db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    q = select(Refund)
    if status:
        q = q.where(Refund.status == status)
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = (await db.execute(q.order_by(Refund.created_at.desc()).limit(limit).offset(offset))).scalars().all()
    return {"total": total, "items": [await views.refund_detail(db, r) for r in rows]}


@router.post("/refunds/{refund_id}/withdraw")
async def withdraw_refund(refund_id: UUID, body: RemarkBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        r = await refunds.withdraw(db, user, refund_id, body.remark)
        await db.commit()
    return views.refund_dict(r)


# ── Finance & Accounts requests (raised here, decided by Finance) ──────────────────────────────────────────────────────

@router.post("/finance-requests", status_code=201)
async def create_finance_request(body: FinanceRequestBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Ask Finance & Accounts to clear a reopening of a paid, rejected admission (`reopen_clearance`) or to confirm the manual expiry of an unresolved
    online payment (`expiry_confirmation`). Bound to the exact state; Finance decides; the approved request is consumed by the action it authorises."""
    async with sap_txn(db):
        r = await finance_requests.create_request(db, user, kind=body.kind, remark=body.remark, payment_id=body.payment_id, admission_id=body.admission_id)
        await db.commit()
    return await views.request_dict(db, r, with_subject=True)


@router.get("/finance-requests")
async def list_finance_requests(kind: Optional[str] = None, status: Optional[str] = None, payment_id: Optional[UUID] = None, admission_id: Optional[UUID] = None,
                                limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    q = select(FinanceRequest)
    if kind:
        q = q.where(FinanceRequest.kind == kind)
    if status:
        q = q.where(FinanceRequest.status == status)
    if payment_id:
        q = q.where(FinanceRequest.payment_id == payment_id)
    if admission_id:
        q = q.where(FinanceRequest.admission_id == admission_id)
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = (await db.execute(q.order_by(FinanceRequest.requested_at.desc()).limit(limit).offset(offset))).scalars().all()
    return {"total": total, "items": [await views.request_dict(db, r, with_subject=True) for r in rows]}            # with the student / payment / admission context (read-only)


@router.post("/finance-requests/{request_id}/withdraw")
async def withdraw_finance_request(request_id: UUID, body: RemarkBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        r = await finance_requests.withdraw(db, user, request_id, body.remark)
        await db.commit()
    return await views.request_dict(db, r)
