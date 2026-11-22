"""SAP Administrator: fee components/structures, obligations and PAYMENTS (online confirmation, offline verify-and-confirm, review).

Online: gateway verification is automatic and server-side, but only THIS administrator action (`/payments/{id}/confirm`) confirms the
payment. Offline: `/payments/{id}/offline-review` verifies the proof against institutional records AND confirms in one action.
Every route requires a SAP-scoped SAP Administrator session."""
from datetime import date
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import require_sap_admin
from app.core.sap import evidence, fees, obligations, payments, verification
from app.core.sap.common import sap_txn
from app.db.base import get_db
from app.models.sap import (
    FeeComponent, FeeObligation, FeeStructure, GatewayVerification, Payment, PaymentConfirmation, PaymentEvent, PaymentStatusHistory,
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
    decision: str
    remark: Optional[str] = None


class CloseBody(_In):
    action: str                    # "expire" | "cancel"
    remark: str                    # mandatory (enforced again in the service)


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
    return {"id": str(p.id), "ref": p.merchant_order_ref, "method": p.method, "status": p.status, "amount": str(p.amount), "currency": p.currency,
            "gateway": p.gateway_code, "is_simulated": p.is_simulated, "admission_id": str(ob.admission_id) if ob else None,
            "student": {"id": str(s.id), "name": s.full_name, "roll": s.student_roll} if s else None, "created_at": _iso(p.created_at), "expires_at": _iso(p.expires_at),
            "verified_at": _iso(p.verified_at), "confirmed_at": _iso(p.confirmed_at), "latest_evidence": latest_ev}


@router.get("/payments")
async def list_payments(status: Optional[str] = None, method: Optional[str] = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                        db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """`status=gateway_verified` is the online confirmation queue; `status=awaiting_offline_review` is the offline evidence queue."""
    q = select(Payment)
    if status:
        q = q.where(Payment.status == status)
    if method:
        q = q.where(Payment.method == method)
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
        p = await payments.admin_close_in_flight(db, user, payment_id, body.action, body.remark)
        await db.commit()
    return {"payment_id": str(p.id), "status": p.status}
