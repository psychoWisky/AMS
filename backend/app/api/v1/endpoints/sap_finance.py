"""SAP Finance & Accounts API (`/sap/finance/**`) - SAP Phase 4.

Every route requires a SAP-scoped FINANCE session (`require_sap_finance`): the single, exclusive Finance & Accounts account. Finance sees payment and
refund information, decides Finance requests (reopening clearance, manual-expiry confirmation) and initiates / checks / resolves refunds. It has NO
route to admissions, clearance forms, windows, structures, batches, fee configuration, offline evidence files, payment confirmation or review
resolution, and no AMS access (the SAP and AMS sessions are separate; the role is exclusive). SAP Administrator routes refuse a Finance session and
these routes refuse an administrator's (tests/test_sap_auth.py sweeps every route)."""
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import require_sap_finance
from app.core.sap import finance_requests, refunds, views
from app.core.sap.common import sap_txn
from app.db.base import get_db
from app.models.sap import FinanceRequest, Payment, Refund
from app.models.user import User

router = APIRouter(prefix="/sap/finance", tags=["SAP Finance & Accounts"])


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DecisionBody(_In):
    decision: str                     # approve | reject
    remark: Optional[str] = None      # optional: whether Finance must always give one is an open AVFU decision


class ResolveBody(_In):
    resolution: str                   # confirmed_refunded | confirmed_not_created
    remark: str                       # mandatory (enforced again in the service)
    verified_with_gateway_provider: bool = False


@router.get("/overview")
async def overview(db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_finance)):
    by_refund = {s: n for s, n in (await db.execute(select(Refund.status, func.count()).group_by(Refund.status))).all()}
    pending = {k: n for k, n in (await db.execute(select(FinanceRequest.kind, func.count()).where(FinanceRequest.status == "pending").group_by(FinanceRequest.kind))).all()}
    return {"refunds_by_status": by_refund, "pending_requests": pending, "unknown_refunds": by_refund.get("unknown", 0) + by_refund.get("submitting", 0),
            "awaiting_initiation": by_refund.get("eligible", 0)}


@router.get("/payments")
async def list_payments(status: Optional[str] = None, method: Optional[str] = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                        db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_finance)):
    q = select(Payment)
    if status:
        q = q.where(Payment.status == status)
    if method:
        q = q.where(Payment.method == method)
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = (await db.execute(q.order_by(Payment.created_at.desc()).limit(limit).offset(offset))).scalars().all()
    return {"total": total, "items": [await views.payment_brief(db, p) for p in rows]}


@router.get("/payments/{payment_id}")
async def payment_detail(payment_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_finance)):
    p = (await db.execute(select(Payment).where(Payment.id == payment_id))).scalar_one_or_none()
    if p is None:
        raise HTTPException(404, "Payment not found.")
    return await views.payment_detail_for_finance(db, p)


# ── refunds ─────────────────────────────────────────────────────────────────────────────────────────────────────────────

@router.get("/refunds")
async def list_refunds(status: Optional[str] = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                       db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_finance)):
    q = select(Refund)
    if status:
        q = q.where(Refund.status == status)
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = (await db.execute(q.order_by(Refund.created_at.desc()).limit(limit).offset(offset))).scalars().all()
    return {"total": total, "items": [await views.refund_detail(db, r) for r in rows]}


@router.get("/refunds/{refund_id}")
async def refund_detail(refund_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_finance)):
    r = (await db.execute(select(Refund).where(Refund.id == refund_id))).scalar_one_or_none()
    if r is None:
        raise HTTPException(404, "Refund not found.")
    return await views.refund_detail(db, r)


@router.post("/refunds/{refund_id}/initiate")
async def initiate_refund(refund_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_finance)):
    """Initiate an `eligible` refund through the payment gateway (FULL amount; there is no amount parameter). The gateway is called at most once; a
    doubtful outcome leaves the refund `unknown` - never `failed` - until Retrieve Refund or Finance's controlled resolution settles it."""
    async with sap_txn(db):
        r = await refunds.initiate(db, user, refund_id)
    return await views.refund_detail(db, r)


@router.post("/refunds/{refund_id}/check")
async def check_refund(refund_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_finance)):
    """Ask the gateway (Retrieve Refund) about a submitting / unknown refund now."""
    async with sap_txn(db):
        r = await refunds.check(db, refund_id, actor_type="finance", actor_id=user.id)
    return await views.refund_detail(db, r)


@router.post("/refunds/{refund_id}/resolve")
async def resolve_refund(refund_id: UUID, body: ResolveBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_finance)):
    """Controlled resolution of a refund whose outcome the gateway could not establish (mandatory remark + attestation; audited)."""
    async with sap_txn(db):
        r = await refunds.resolve_unknown(db, user, refund_id, body.resolution, body.remark, body.verified_with_gateway_provider)
        await db.commit()
    return await views.refund_detail(db, r)


# ── Finance requests (reopening clearance / manual-expiry confirmation) ─────────────────────────────────────────────────

@router.get("/requests")
async def list_requests(kind: Optional[str] = None, status: Optional[str] = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                        db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_finance)):
    q = select(FinanceRequest)
    if kind:
        q = q.where(FinanceRequest.kind == kind)
    if status:
        q = q.where(FinanceRequest.status == status)
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = (await db.execute(q.order_by(FinanceRequest.requested_at.desc()).limit(limit).offset(offset))).scalars().all()
    return {"total": total, "items": [await views.request_dict(db, r, with_subject=True) for r in rows]}


@router.get("/requests/{request_id}")
async def request_detail(request_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_finance)):
    r = (await db.execute(select(FinanceRequest).where(FinanceRequest.id == request_id))).scalar_one_or_none()
    if r is None:
        raise HTTPException(404, "Finance request not found.")
    d = await views.request_dict(db, r, with_subject=True)
    p = await db.get(Payment, r.payment_id)
    d["payment_detail"] = await views.payment_detail_for_finance(db, p)
    d["context"] = await views.request_context(db, r)
    return d


@router.post("/requests/{request_id}/decision")
async def decide_request(request_id: UUID, body: DecisionBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_finance)):
    """Explicitly APPROVE or REJECT a pending request. The decision, actor and time are immutable. An approval can only be used while the subject is
    unchanged; it is consumed exactly once by the SAP Administrator's action."""
    async with sap_txn(db):
        r = await finance_requests.decide(db, user, request_id, body.decision, body.remark)
        await db.commit()
    return await views.request_dict(db, r, with_subject=True)
