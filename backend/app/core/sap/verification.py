"""Server-side verification of ONLINE payments.

KNOWN LIMIT (reviewed, L1): the gateway status query is made BEFORE any row lock is taken (`verify_payment`), so a slow real gateway never
holds a payment lock; only the short apply step is locked. A callback is handled in its own request, so a slow gateway delays only that call.

A browser return, a client-side message or even an authenticated callback is only a HINT to go and verify: payment status never comes
from them. Verification = (callbacks) cryptographic signature check by the gateway adapter, then ALWAYS an authoritative server-to-server
status query; the outcome (accepted / mismatch / not_success) is stored append-only with its sanitized response and hash. A successful,
amount-and-currency-matching result moves the payment to `gateway_verified` ONLY — it never confirms the payment, marks the obligation
paid or touches the admission; those are a SAP administrator's separate, explicit actions (`payments.confirm_online`).

Idempotency and ordering: every message is stored once (`dedupe_key` UNIQUE; a replayed callback is recognised and not re-applied),
state changes are made under a row lock and validated by the database's transition table, terminal/verified states never move
backwards, stale or out-of-order messages are recorded and ignored, and contradictions (late success after failure, failure after
verification, amount/currency mismatch) go to `needs_review`. A callback may only touch a payment of the SAME gateway."""
import hashlib
import logging
import uuid
from typing import Mapping, Optional

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.sap import payments
from app.core.sap.common import now
from app.core.sap.gateways import get_gateway, simulator_allowed
from app.core.sap.gateways.base import (
    GatewayNotConfigured, InvalidCallback, STATUS_CANCELLED, STATUS_FAILED, STATUS_PENDING, STATUS_SUCCESS, STATUS_UNKNOWN,
)
from app.core.sap.sap_audit import audit
from app.models.sap import GatewayVerification, Payment, PaymentEvent

_MIN_VERIFY_INTERVAL_SECONDS = 5
security_log = logging.getLogger("sap.security")


def _sha(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


async def record_event(db: AsyncSession, *, gateway_code: str, source: str, kind: str, ref: Optional[str], payload: Optional[dict],
                       raw_sha256: Optional[str], signature_state: str, dedupe_key: str, payment_id=None) -> tuple[uuid.UUID, bool]:
    """Insert once (`ON CONFLICT DO NOTHING` on the unique dedupe key). Returns (event_id, newly_created)."""
    stmt = pg_insert(PaymentEvent).values(
        id=uuid.uuid4(), payment_id=payment_id, gateway_code=gateway_code, source=source, event_kind=kind, merchant_order_ref=ref,
        sanitized_payload=payload, raw_body_sha256=raw_sha256, signature_state=signature_state, dedupe_key=dedupe_key, received_at=now(),
    ).on_conflict_do_nothing(index_elements=["dedupe_key"]).returning(PaymentEvent.id)
    eid = (await db.execute(stmt)).scalar_one_or_none()
    if eid is not None:
        return eid, True
    return (await db.execute(select(PaymentEvent.id).where(PaymentEvent.dedupe_key == dedupe_key))).scalar_one(), False


async def _set_outcome(db: AsyncSession, event_id, outcome: str, payment_id=None) -> None:
    vals = {"outcome": outcome, "processed_at": now()}
    if payment_id is not None:
        vals["payment_id"] = payment_id
    await db.execute(update(PaymentEvent).where(PaymentEvent.id == event_id, PaymentEvent.outcome.is_(None)).values(**vals))


async def process_callback(db: AsyncSession, gateway_code: str, raw_body: bytes, headers: Mapping[str, str], query: Mapping[str, str]) -> dict:
    """Handle a gateway callback end-to-end and COMMIT. Raises HTTPException(404) for an unknown gateway and (400) for anything that
    fails authentication — with a generic message that reveals nothing."""
    try:
        gw = get_gateway(gateway_code)
    except GatewayNotConfigured:
        raise HTTPException(404, "Not found.")
    raw_sha = hashlib.sha256(raw_body).hexdigest()
    try:
        note = gw.verify_callback(raw_body, headers, query)
    except GatewayNotConfigured:
        raise HTTPException(404, "Not found.")
    except InvalidCallback:
        # NOT persisted: anyone can send unauthenticated bodies, so storing each one would let a stranger grow the event table without bound.
        # Only an operational log line (hash prefix, size, gateway — never the body) is written; the endpoint's rate limiter bounds even that.
        security_log.warning("rejected gateway callback: authentication failed gateway=%s body_sha256=%s bytes=%d", gw.code, raw_sha[:16], len(raw_body))
        raise HTTPException(400, "Invalid callback.")
    pay = (await db.execute(select(Payment).where(Payment.merchant_order_ref == note.merchant_order_ref))).scalar_one_or_none()
    key = _sha(gw.code, "callback", note.merchant_order_ref, raw_sha)
    if pay is None:
        eid, _n = await record_event(db, gateway_code=gw.code, source="callback", kind="callback_unknown_order", ref=note.merchant_order_ref[:64],
                                     payload=dict(note.sanitized), raw_sha256=raw_sha, signature_state="valid", dedupe_key=key)
        await _set_outcome(db, eid, "unknown_order")
        await db.commit()
        return {"outcome": "unknown_order"}
    if pay.gateway_code != gw.code or pay.is_simulated != gw.is_simulated or pay.method != "online":
        eid, _n = await record_event(db, gateway_code=gw.code, source="callback", kind="callback_gateway_mismatch", ref=note.merchant_order_ref[:64],
                                     payload={"reason": "payment belongs to another gateway"}, raw_sha256=raw_sha, signature_state="valid",
                                     dedupe_key=key, payment_id=pay.id)
        await _set_outcome(db, eid, "rejected_gateway_mismatch")
        await db.commit()
        raise HTTPException(400, "Invalid callback.")
    # Lock the payment BEFORE inserting the event: the event's foreign key takes a shared lock on the payment row, and two concurrent
    # callbacks that each held it would then deadlock trying to lock the row exclusively. Callbacks for one payment are serialized here.
    await payments.lock_payment(db, pay.id)
    eid, created = await record_event(db, gateway_code=gw.code, source="callback", kind=f"callback_{note.status}", ref=pay.merchant_order_ref,
                                      payload=dict(note.sanitized), raw_sha256=raw_sha, signature_state="valid", dedupe_key=key, payment_id=pay.id)
    if not created:
        prior = (await db.execute(select(PaymentEvent.outcome).where(PaymentEvent.id == eid))).scalar_one()
        if prior is not None:                                   # an already-processed replay: nothing to do
            await db.commit()
            return {"outcome": "duplicate"}
    outcome = await verify_payment(db, pay.id, event_id=eid, signature_valid=True, actor_type="gateway")
    await _set_outcome(db, eid, outcome)
    await db.commit()
    return {"outcome": outcome}


async def verify_payment(db: AsyncSession, payment_id, *, event_id=None, signature_valid: Optional[bool] = None, actor_type: str = "system") -> str:
    """Ask the gateway for the AUTHORITATIVE status and apply it (does not commit). Returns an outcome label."""
    p0 = (await db.execute(select(Payment).where(Payment.id == payment_id))).scalar_one_or_none()
    if p0 is None or p0.method != "online":
        raise HTTPException(404, "Online payment not found.")
    if p0.is_simulated and not simulator_allowed():
        raise HTTPException(503, "The payment simulator is not available in this environment.")
    try:
        gw = get_gateway(p0.gateway_code)
    except GatewayNotConfigured:
        raise HTTPException(503, "The payment gateway is not available.")
    st = await gw.query_status(p0.merchant_order_ref)           # network I/O happens BEFORE any row lock is taken
    p = await payments.lock_payment(db, payment_id)
    p.last_verify_attempt_at = now()
    cur = p.status
    expired = payments.is_expired(p)                           # enforced HERE, on the backend, for every caller (callback, poll, worker, admin)

    async def expire() -> str:
        await payments.record_transition(db, p, "expired", actor_type, None, "payment expired without a gateway result", event_id)
        audit(db, None, "payment.expired", "payment", p.id, new={"expires_at": p.expires_at}, actor_kind="SYSTEM")
        return "expired"

    if st.status == STATUS_UNKNOWN:
        if expired and cur in ("created", "initiated", "pending"):
            return await expire()
        await db.flush()
        return "unknown"

    def record(outcome: str) -> GatewayVerification:
        v = GatewayVerification(
            payment_id=p.id, event_id=event_id, signature_valid=signature_valid, status_query_status=st.status, gateway_txn_ref=st.gateway_txn_ref,
            gateway_amount=st.amount, gateway_currency=st.currency, raw_response_sha256=st.raw_sha256, sanitized_response=dict(st.sanitized), outcome=outcome)
        db.add(v)
        return v

    if st.status == STATUS_SUCCESS:
        amount_ok = st.amount is not None and st.amount == p.amount and (st.currency or "") == p.currency
        record("accepted" if amount_ok else "mismatch")
        await db.flush()
        if cur in ("gateway_verified", "confirmed"):
            return "duplicate_success"
        if cur == "needs_review":
            return "already_in_review"
        if expired and cur in ("created", "initiated", "pending"):
            # A success that arrives after the deadline is NEVER treated as an ordinary verified payment: the verification evidence above is
            # kept, nothing is credited, and an administrator decides (money may have been received).
            if cur == "created":
                await payments.record_transition(db, p, "initiated", "system", None, "gateway activity before checkout was recorded", event_id)
            await payments.record_transition(db, p, "needs_review", "gateway" if actor_type == "gateway" else actor_type, None, "success reported after the payment expired", event_id)
            audit(db, None, "payment.needs_review", "payment", p.id, new={"reason": "late success after expiry"}, actor_kind="SYSTEM")
            return "late_success_after_expiry"
        if cur in ("failed", "cancelled", "expired"):
            await payments.record_transition(db, p, "needs_review", "gateway" if actor_type == "gateway" else actor_type, None, "success reported after the payment was closed", event_id)
            audit(db, None, "payment.needs_review", "payment", p.id, new={"reason": "late success"}, actor_kind="SYSTEM")
            return "late_success_review"
        if cur == "created":
            await payments.record_transition(db, p, "initiated", "system", None, "gateway activity before checkout was recorded", event_id)
            cur = "initiated"
        if not amount_ok:
            await payments.record_transition(db, p, "needs_review", actor_type, None, "gateway amount or currency differs from the obligation", event_id)
            audit(db, None, "payment.needs_review", "payment", p.id, new={"reason": "amount/currency mismatch"}, actor_kind="SYSTEM")
            return "mismatch"
        if st.gateway_txn_ref and p.gateway_txn_ref is None:
            p.gateway_txn_ref = st.gateway_txn_ref
        await payments.record_transition(db, p, "gateway_verified", actor_type, None, "authoritative server-side verification succeeded", event_id)
        p.verified_at = now()
        await db.flush()
        audit(db, None, "payment.gateway_verified", "payment", p.id, new={"amount": p.amount, "ref": p.merchant_order_ref}, actor_kind="SYSTEM")
        return "verified"

    if st.status in (STATUS_FAILED, STATUS_CANCELLED):
        record("not_success")
        await db.flush()
        target = "failed" if st.status == STATUS_FAILED else "cancelled"
        if cur in ("created", "initiated", "pending"):
            await payments.record_transition(db, p, target, actor_type, None, f"gateway reports {st.status}", event_id)
            return target
        if cur == "gateway_verified":
            await payments.record_transition(db, p, "needs_review", actor_type, None, f"gateway now reports {st.status} for a verified payment", event_id)
            return "contradiction"
        return "ignored_stale"

    if st.status == STATUS_PENDING:
        if expired and cur in ("created", "initiated", "pending"):
            return await expire()
        if cur == "initiated":
            await payments.record_transition(db, p, "pending", actor_type, None, "gateway reports pending", event_id)
            return "pending"
        await db.flush()
        return "ignored_stale" if cur != "pending" else "still_pending"
    await db.flush()
    return "ignored"


async def verify_on_demand(db: AsyncSession, payment_id, actor_type: str = "system", force: bool = False) -> Optional[str]:
    """Re-verify an in-flight online payment (student status poll, browser return, reconcile, admin button). Rate limited unless forced.
    Commits. Returns the outcome, or None when skipped."""
    p = (await db.execute(select(Payment).where(Payment.id == payment_id))).scalar_one_or_none()
    if p is None or p.method != "online" or p.status not in ("created", "initiated", "pending"):
        return None
    last = p.last_verify_attempt_at
    if not force and last is not None and (now() - last).total_seconds() < _MIN_VERIFY_INTERVAL_SECONDS:
        return None
    outcome = await verify_payment(db, payment_id, actor_type=actor_type)
    await db.commit()
    return outcome


async def handle_return(db: AsyncSession, gateway_code: str, ref: Optional[str]) -> None:
    """The browser came back from the gateway. Records the visit (at most one event per payment per minute) and triggers a verification.
    Nothing in the request is trusted: only the payment reference is used, to look the payment up."""
    try:
        gw = get_gateway(gateway_code)
    except GatewayNotConfigured:
        raise HTTPException(404, "Not found.")
    ref = (ref or "").strip()[:64]
    pay = (await db.execute(select(Payment).where(Payment.merchant_order_ref == ref))).scalar_one_or_none() if ref else None
    if pay is None or pay.gateway_code != gw.code:
        return
    bucket = now().strftime("%Y%m%d%H%M")
    await record_event(db, gateway_code=gw.code, source="return", kind="browser_return", ref=pay.merchant_order_ref, payload={"note": "unauthenticated browser return"},
                       raw_sha256=None, signature_state="not_applicable", dedupe_key=_sha(gw.code, "return", pay.merchant_order_ref, bucket), payment_id=pay.id)
    await db.commit()
    await verify_on_demand(db, pay.id, "system")
