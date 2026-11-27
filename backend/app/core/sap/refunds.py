"""Refunds (SAP Phase 4): FULL refunds of online payments, decided by SAP Administrator and initiated by Finance & Accounts.

Rules (AVFU-confirmed) and how they are enforced
  * SAP Admin decides eligibility (`decide_eligibility`, mandatory remark; the decision is recorded either way); only Finance initiates (`initiate`).
  * FULL refunds only: there is no amount in any API - the refund amount IS the payment amount (database trigger 0063 refuses anything else).
  * Only a CONFIRMED payment of a REJECTED admission can be refunded (AVFU): a payment under manual review is never refundable - its review must
    first reach a recorded outcome (service: clear 409; the database function `sap_refund_payment_problem` re-checks, again at initiation).
  * The PAYMENT is never changed: it stays `confirmed` / in review and attached to its admission; the refund is tracked in its own tables with an
    immutable history. A refund never reopens an admission, never resets an obligation, never touches a payment.
  * One ACTIVE refund per payment (partial unique index): `unknown` BLOCKS any other refund of that payment until it is resolved.
  * Gateway: `create_refund` is called AT MOST ONCE per refund (never retried, by construction). The refund row is committed as `submitting` with its
    unique `merc_refund_ref_no` BEFORE the call. A timeout / outage / unusable answer makes the refund `unknown` - NEVER `failed`. `failed` only when the
    gateway DEFINITIVELY refused (or provably nothing was sent). An `unknown` or stuck `submitting` refund is resolved by RETRIEVE REFUND
    (`check`, and the reconciliation worker); if the gateway still cannot say, Finance resolves it with a mandatory remark and an attestation
    (`resolve_unknown`); a new refund after `failed` needs a fresh SAP Admin eligibility decision and gets a new reference.
Lock order: payment -> refund. No lock is held during a gateway call."""
import logging
import uuid
from datetime import timedelta
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.sap import payments, schedule
from app.core.sap.common import need_remark, now
from app.core.sap.gateways import client as gateway_client
from app.core.sap.gateways import get_gateway, retrieval_window_days
from app.core.sap.gateways.base import (
    GatewayError, GatewayNotConfigured, GatewayRejected, REFUND_FAILED, REFUND_NOT_FOUND, REFUND_SUCCESS, RefundRequest, RefundResult,
)
from app.core.sap.sap_audit import audit
from app.models.sap import (
    ACTIVE_REFUND_STATUSES, FeeObligation, Payment, Refund, RefundDecision, RefundHistory, SemesterAdmission,
)

logger = logging.getLogger("sap.refunds")
SUBMITTING_GRACE = timedelta(minutes=5)         # a `submitting` refund older than this with no gateway record is surfaced as `unknown`
OUTAGE_ABORT_AFTER = 3


class RefundGatewayUnavailable(HTTPException):
    def __init__(self, kind: str = "error") -> None:
        super().__init__(503, "The payment gateway could not be reached or gave no usable answer. Nothing was changed; please try again shortly.")
        self.kind = kind


def _hist(db: AsyncSession, r: Refund, to: str, actor_type: str, actor_id=None, reason: Optional[str] = None) -> None:
    db.add(RefundHistory(refund_id=r.id, from_status=r.status, to_status=to, actor_type=actor_type, actor_id=actor_id, reason=reason))
    r.status = to
    r.version = (r.version or 1) + 1


async def _lock_refund(db: AsyncSession, refund_id) -> Refund:
    r = (await db.execute(select(Refund).where(Refund.id == refund_id).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if r is None:
        raise HTTPException(404, "Refund not found.")
    return r


async def _lock_pair(db: AsyncSession, refund_id) -> tuple[Payment, Refund]:
    """Lock order: payment -> refund."""
    pid = (await db.execute(select(Refund.payment_id).where(Refund.id == refund_id))).scalar_one_or_none()
    if pid is None:
        raise HTTPException(404, "Refund not found.")
    p = await payments.lock_payment(db, pid)
    return p, await _lock_refund(db, refund_id)


async def _problem(db: AsyncSession, p: Payment) -> Optional[str]:
    """The same preconditions as the database function `sap_refund_payment_problem`, for a clear 409."""
    if p.method != "online" or p.gateway_code is None or p.gateway_txn_ref is None:
        return "Only an online payment with a recorded gateway transaction can be refunded (refunds go through the payment gateway)."
    if p.status == "confirmed":
        adm_status = (await db.execute(select(SemesterAdmission.status).join(FeeObligation, FeeObligation.admission_id == SemesterAdmission.id)
                                       .where(FeeObligation.id == p.obligation_id))).scalar_one()
        if adm_status != "rejected":
            return "A payment that satisfies an admission can be refunded only while that admission is rejected."
        return None
    if p.status == "needs_review":
        return "A payment under manual review cannot be refunded: the review must first reach a recorded outcome."
    return "Only a confirmed payment can be refunded."


# ── SAP Administrator ──────────────────────────────────────────────────────────────────────────────────────────────────

async def decide_eligibility(db: AsyncSession, admin, payment_id, decision: str, remark: Optional[str], reason: Optional[str] = None) -> Optional[Refund]:
    """SAP Administrator: `eligible` (creates the refund, waiting for Finance) or `ineligible` (recorded; nothing else happens). Mandatory remark."""
    remark = need_remark(remark, "A remark")
    if decision not in ("eligible", "ineligible"):
        raise HTTPException(422, "Decision must be eligible or ineligible.")
    p = await payments.lock_payment(db, payment_id)
    if p.status == "needs_review":                                  # AVFU: the decision is made only after the review is completed (either way)
        raise HTTPException(409, "A payment under manual review cannot be decided yet: the review must first reach a recorded outcome.")
    if decision == "ineligible":
        db.add(RefundDecision(payment_id=p.id, decision="ineligible", remark=remark, decided_by=admin.id))
        await db.flush()
        audit(db, admin, "refund.ineligible", "payment", p.id, meta={"remark": remark})
        return None
    # 1. Cheap gate WITHOUT any further lock: a payment that cannot qualify (not confirmed, not online ...) is refused here. This matters for lock order: `admission.close`
    #    locks obligation -> admission -> payment (only `created` / `awaiting_evidence` payments), so taking obligation / admission locks while holding such a payment's lock
    #    could deadlock with it. A CONFIRMED payment is never locked by `close`, so the order below cannot cycle with it.
    problem = await _problem(db, p)
    if problem:
        raise HTTPException(409, problem)
    # 2. Serialise with a REOPENING of the same admission (payment -> obligation -> admission, the order `confirm` uses; `reopen` takes obligations -> admission): each rule
    #    reads the other's state ("refundable only while rejected" / "no reopening while a refund exists"), so without a shared lock both could commit.
    adm_id = (await db.execute(select(FeeObligation.admission_id).where(FeeObligation.id == p.obligation_id).with_for_update())).scalar_one()
    await db.execute(select(SemesterAdmission.id).where(SemesterAdmission.id == adm_id).with_for_update())
    # 3. Re-check under the locks: the admission may have been reopened (or the refund situation changed) while this request waited for them.
    problem = await _problem(db, p)
    if problem:
        raise HTTPException(409, problem)
    active = (await db.execute(select(Refund.status).where(Refund.payment_id == p.id, Refund.status.in_(ACTIVE_REFUND_STATUSES)))).scalar_one_or_none()
    if active:
        raise HTTPException(409, f"This payment already has a refund in progress (status: {active}). It must be completed or resolved first.")
    reason = reason or "admission_rejected"
    if reason != "admission_rejected":                              # the only refundable case (AVFU); no other category exists
        raise HTTPException(422, "The only refund reason is a rejected admission.")
    r = Refund(payment_id=p.id, amount=p.amount, currency=p.currency, status="eligible", reason=reason, merc_refund_ref_no="SAPR-" + uuid.uuid4().hex,
               gateway_code=p.gateway_code, is_simulated=p.is_simulated, eligible_by=admin.id, eligible_remark=remark)
    db.add(r)
    await db.flush()
    db.add(RefundHistory(refund_id=r.id, from_status=None, to_status="eligible", actor_type="admin", actor_id=admin.id, reason=remark))
    db.add(RefundDecision(payment_id=p.id, refund_id=r.id, decision="eligible", reason=reason, remark=remark, decided_by=admin.id))
    await db.flush()
    audit(db, admin, "refund.eligible", "refund", r.id, new={"payment_id": p.id, "amount": r.amount, "reason": reason, "ref": r.merc_refund_ref_no}, meta={"remark": remark})
    return r


async def withdraw(db: AsyncSession, admin, refund_id, remark: Optional[str]) -> Refund:
    """SAP Administrator withdraws an eligibility decision BEFORE Finance initiated the refund."""
    remark = need_remark(remark, "A remark")
    p, r = await _lock_pair(db, refund_id)
    if r.status != "eligible":
        raise HTTPException(409, f"Only a refund still waiting for Finance can be withdrawn (status: {r.status}).")
    _hist(db, r, "withdrawn", "admin", admin.id, remark)
    db.add(RefundDecision(payment_id=p.id, refund_id=r.id, decision="withdrawn", remark=remark, decided_by=admin.id))
    await db.flush()
    audit(db, admin, "refund.withdraw", "refund", r.id, meta={"remark": remark})
    return r


# ── Finance & Accounts ─────────────────────────────────────────────────────────────────────────────────────────────────

async def initiate(db: AsyncSession, finance, refund_id) -> Refund:
    """Finance & Accounts initiates an `eligible` refund. COMMITS internally in steps so that no lock is held during the gateway call."""
    p, r = await _lock_pair(db, refund_id)
    if r.status != "eligible":
        hint = {"submitting": "It is already being submitted.", "unknown": "Its outcome is unknown: check it with the gateway or resolve it first.",
                "succeeded": "It has already succeeded.", "failed": "It failed; the SAP Administrator must decide eligibility again.",
                "withdrawn": "Its eligibility was withdrawn."}.get(r.status, "")
        raise HTTPException(409, f"This refund cannot be initiated (status: {r.status}). {hint}".strip())
    problem = await _problem(db, p)
    if problem:
        raise HTTPException(409, problem)
    r.initiated_by, r.initiated_at, r.next_check_at = finance.id, now(), now() + timedelta(minutes=5)
    _hist(db, r, "submitting", "finance", finance.id, "refund initiated by Finance & Accounts")
    audit(db, finance, "refund.initiate", "refund", r.id, new={"payment_id": p.id, "amount": r.amount, "ref": r.merc_refund_ref_no})
    req = RefundRequest(merc_refund_ref_no=r.merc_refund_ref_no, merchant_order_ref=p.merchant_order_ref, gateway_txn_ref=p.gateway_txn_ref,
                        gateway_txn_date=p.gateway_txn_date, txn_amount=p.amount, refund_amount=r.amount, currency=p.currency)
    rid, pid, code, fin_id = r.id, p.id, p.gateway_code, finance.id
    await db.commit()                                              # step 1: `submitting` + the unique reference are durable BEFORE the call
    outcome: tuple[str, dict] | None = None
    try:                                                           # step 2: ONE gateway call, no locks held, never retried
        res = await gateway_client.create_refund(get_gateway(code), req, payment_id=pid)
        if res.status == REFUND_SUCCESS:
            outcome = ("succeeded", {"id": res.gateway_refund_id, "status": res.raw_status, "date": res.refund_date, "why": "gateway reports the refund done"})
        elif res.status == REFUND_FAILED:
            outcome = ("failed", {"status": res.raw_status, "why": "gateway refused the refund"})
        else:
            outcome = ("unknown", {"status": res.raw_status, "why": "the gateway's answer could not be interpreted"})
    except GatewayNotConfigured:
        outcome = ("failed", {"why": "no usable gateway: nothing was sent"})            # provably never sent
    except GatewayRejected:
        outcome = ("failed", {"why": "the gateway refused the request"})                 # a definitive refusal
    except GatewayError as exc:
        outcome = ("unknown", {"why": f"gateway call did not complete ({exc.kind}); the refund may or may not exist"})
    except HTTPException:
        outcome = ("failed", {"why": "no usable gateway: nothing was sent"})
    return await _apply(db, rid, outcome[0], outcome[1], actor_type="finance", actor_id=fin_id)


async def _apply(db: AsyncSession, refund_id, to: str, info: dict, *, actor_type: str, actor_id=None) -> Refund:
    """Apply a result to a `submitting` / `unknown` refund (step 3). A refund someone else already settled is returned untouched."""
    p, r = await _lock_pair(db, refund_id)
    if r.status not in ("submitting", "unknown") or to == r.status:
        r.last_checked_at, r.next_check_at = now(), now() + schedule.backoff(r.initiated_at or r.created_at)
        await db.commit()
        return r
    if to in ("succeeded", "failed"):
        r.completed_at = now()
        if to == "succeeded":
            r.gateway_refund_id = info.get("id") or r.gateway_refund_id
            r.gateway_refund_date = info.get("date") or r.gateway_refund_date
        r.gateway_refund_status = (info.get("status") or "")[:30] or r.gateway_refund_status
        r.next_check_at = None
    else:
        r.next_check_at = now() + schedule.backoff(r.initiated_at or r.created_at)
    r.last_checked_at = now()
    _hist(db, r, to, actor_type, actor_id, info.get("why"))
    audit(db, actor_id if actor_type in ("finance", "admin") else None, f"refund.{to}", "refund", r.id, new={"status": to, "payment_id": r.payment_id},
          meta={"why": info.get("why")}, actor_kind=None if actor_type in ("finance", "admin") else "SYSTEM")
    await db.commit()
    return r


async def check(db: AsyncSession, refund_id, *, actor_type: str = "reconciler", actor_id=None, force_unknown: bool = False) -> Refund:
    """Ask the gateway (RETRIEVE REFUND, by our unique reference) about a `submitting` / `unknown` refund and apply the answer. Never creates or
    retries a refund. `not_found` changes nothing (it is NOT proof the refund does not exist) - except that a `submitting` refund older than the
    grace period is surfaced as `unknown`. Raises `RefundGatewayUnavailable` when the gateway gave no usable answer. Commits."""
    r = (await db.execute(select(Refund).where(Refund.id == refund_id))).scalar_one_or_none()
    if r is None:
        raise HTTPException(404, "Refund not found.")
    if r.status not in ("submitting", "unknown"):
        return r
    ref, code, pid, status0, started = r.merc_refund_ref_no, r.gateway_code, r.payment_id, r.status, r.initiated_at or r.created_at
    try:
        res = await gateway_client.query_refund(get_gateway(code), ref, payment_id=pid, source=actor_type)
    except GatewayError as exc:
        await db.rollback()
        raise RefundGatewayUnavailable(exc.kind)
    except HTTPException:
        await db.rollback()
        raise RefundGatewayUnavailable("not_configured")
    if res.status == REFUND_SUCCESS:
        return await _apply(db, refund_id, "succeeded", {"id": res.gateway_refund_id, "status": res.raw_status, "date": res.refund_date,
                                                         "why": "Retrieve Refund reports the refund done"}, actor_type=actor_type, actor_id=actor_id)
    if res.status == REFUND_FAILED:
        return await _apply(db, refund_id, "failed", {"status": res.raw_status, "why": "Retrieve Refund reports the refund failed"}, actor_type=actor_type, actor_id=actor_id)
    if status0 == "submitting" and now() - started > SUBMITTING_GRACE:      # not found / unusable after the grace period: surface it, never assume failure
        return await _apply(db, refund_id, "unknown", {"why": "no refund outcome could be established from the gateway"}, actor_type=actor_type, actor_id=actor_id)
    return await _apply(db, refund_id, status0, {}, actor_type=actor_type, actor_id=actor_id)       # unchanged; reschedules


async def resolve_unknown(db: AsyncSession, finance, refund_id, resolution: str, remark: Optional[str], attested: bool) -> Refund:
    """Finance & Accounts' CONTROLLED resolution of a refund whose outcome the gateway could not establish. Mandatory remark and an explicit
    attestation that the outcome was verified with the gateway provider (e.g. in its merchant dashboard). The gateway is asked first: if it can now
    answer, ITS answer is applied and the manual resolution is refused. `confirmed_not_created` -> failed (a new eligibility decision and a new
    reference are then needed); `confirmed_refunded` -> succeeded."""
    remark = need_remark(remark, "A remark")
    if resolution not in ("confirmed_refunded", "confirmed_not_created"):
        raise HTTPException(422, "Resolution must be confirmed_refunded or confirmed_not_created.")
    if not attested:
        raise HTTPException(422, "Confirm that you verified the outcome with the payment gateway provider.")
    r0 = (await db.execute(select(Refund).where(Refund.id == refund_id))).scalar_one_or_none()
    if r0 is None:
        raise HTTPException(404, "Refund not found.")
    if r0.status != "unknown":
        raise HTTPException(409, f"Only a refund with an unknown outcome can be resolved manually (status: {r0.status}).")
    try:
        r1 = await check(db, refund_id, actor_type="finance", actor_id=finance.id)
        if r1.status != "unknown":
            raise HTTPException(409, f"The gateway has now answered: the refund is {r1.status}. Its answer was applied; no manual resolution is needed.")
    except RefundGatewayUnavailable:
        await db.refresh(finance)                                  # `check` rolled the session back, which expired the caller's user object
        # the gateway cannot establish it: this is exactly when the controlled resolution applies
    p, r = await _lock_pair(db, refund_id)
    if r.status != "unknown":
        raise HTTPException(409, f"The refund changed in the meantime (status: {r.status}).")
    to = "succeeded" if resolution == "confirmed_refunded" else "failed"
    r.resolution, r.resolved_by, r.resolved_at, r.resolution_remark, r.completed_at, r.next_check_at = resolution, finance.id, now(), remark, now(), None
    _hist(db, r, to, "finance", finance.id, f"resolved by Finance & Accounts ({resolution}): {remark}")
    audit(db, finance, "refund.resolve", "refund", r.id, new={"status": to, "resolution": resolution, "payment_id": r.payment_id}, meta={"remark": remark})
    return r


# ── reconciliation of refunds ──────────────────────────────────────────────────────────────────────────────────────────

async def reconcile_due(db: AsyncSession, limit: int = 20, *, force: bool = False) -> dict:
    """The reconciliation worker's pass over refunds: Retrieve Refund for every `submitting` / `unknown` refund that is due. One failing refund never
    ends the pass; three consecutive gateway failures do (an outage). Returns counts."""
    window = retrieval_window_days()
    q = select(Refund.id).where(Refund.status.in_(("submitting", "unknown")))
    if not force:
        q = q.where(or_(Refund.next_check_at.is_(None), Refund.next_check_at <= now()))
    if window:
        q = q.where(Refund.created_at >= now() - timedelta(days=window))
    ids = list((await db.execute(q.order_by(Refund.next_check_at.asc().nulls_first()).limit(limit))).scalars().all())
    await db.rollback()
    out = {"polled": 0, "resolved": 0, "gateway_errors": 0}
    consecutive = 0
    for rid in ids:
        out["polled"] += 1
        try:
            r = await check(db, rid, actor_type="reconciler")
            consecutive = 0
            if r.status in ("succeeded", "failed"):
                out["resolved"] += 1
        except RefundGatewayUnavailable:
            await db.rollback()
            out["gateway_errors"] += 1
            consecutive += 1
        except Exception:                                          # noqa: BLE001 - one problem refund never ends the pass
            await db.rollback()
            logger.exception("could not reconcile refund %s", rid)
            consecutive = 0
        if consecutive >= OUTAGE_ABORT_AFTER:
            out["aborted_gateway_outage"] = True
            break
    return out
