"""Server-side verification of ONLINE payments.

GATEWAY I/O NEVER HOLDS A PAYMENT LOCK (Phase 3): the status query (`fetch_status`, via the guarded client: timeout, bounded read-only
retry, response validation, attempt log) is made BEFORE any row lock is taken, in the verification path AND in the callback path; only the
short apply step (`apply_status`) is locked. A gateway outage raises `GatewayUnavailable` (HTTP 503): nothing is changed, the payment stays
as it was, and the failed attempt is on record in `ams_sap_gateway_attempts` (so an outage is distinguishable from a failed payment).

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

from app.core.sap import payments, schedule
from app.core.sap.common import now
from app.core.sap.gateways import client as gateway_client
from app.core.sap.gateways import get_gateway, simulator_allowed
from app.core.sap.gateways.base import (
    GatewayError, GatewayNotConfigured, GatewayStatus, InvalidCallback, STATUS_CANCELLED, STATUS_FAILED, STATUS_PENDING, STATUS_SUCCESS, STATUS_UNKNOWN,
)
from app.core.sap.sap_audit import audit
from app.models.sap import FeeObligation, GatewayVerification, Payment, PaymentEvent, PaymentStatusHistory

_MIN_VERIFY_INTERVAL_SECONDS = 5
_IN_FLIGHT = ("created", "initiated", "pending")
_CLOSED_ONLINE = ("expired", "failed", "cancelled")
security_log = logging.getLogger("sap.security")


class GatewayUnavailable(HTTPException):
    """The gateway could not give an authoritative answer (timeout, connection, service error, malformed response, not configured).
    Nothing was changed. `kind` is the attempt-log label; callers that can retry later (worker, reconciliation) catch this specifically."""

    def __init__(self, kind: str = "error") -> None:
        super().__init__(503, "The payment gateway could not be reached or gave no usable answer. Nothing was changed; please try again shortly.")
        self.kind = kind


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
    fails authentication - with a generic message that reveals nothing. If the authoritative status query then fails (outage) the
    authenticated callback is kept as an UNPROCESSED event (outcome NULL; reconciliation reports it) and 503 is returned so the gateway
    retries; a retry of the same body is processed normally (an unprocessed event is not a duplicate)."""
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
        # Only an operational log line (hash prefix, size, gateway - never the body) is written; the endpoint's rate limiter bounds even that.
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
    pid, ref = pay.id, pay.merchant_order_ref
    # An already-PROCESSED replay needs no gateway call at all.
    prior = (await db.execute(select(PaymentEvent.outcome).where(PaymentEvent.dedupe_key == key))).scalar_one_or_none()
    if prior is not None:
        await db.commit()
        return {"outcome": "duplicate"}
    # Authoritative query BEFORE any lock (a slow gateway never holds the payment row). The callback itself is only a hint.
    try:
        _p0, st = await fetch_status(db, pid, source="gateway")
    except GatewayUnavailable:
        await db.rollback()
        eid, _n = await record_event(db, gateway_code=gw.code, source="callback", kind=f"callback_{note.status}", ref=ref, payload=dict(note.sanitized),
                                     raw_sha256=raw_sha, signature_state="valid", dedupe_key=key, payment_id=pid)
        await db.commit()                                      # kept UNPROCESSED (outcome NULL): reconciliation reports it, a retry re-processes it
        raise
    # Lock the payment BEFORE inserting the event: the event's foreign key takes a shared lock on the payment row, and two concurrent
    # callbacks that each held it would then deadlock trying to lock the row exclusively. Callbacks for one payment are serialized here.
    await payments.lock_payment(db, pid)
    eid, created = await record_event(db, gateway_code=gw.code, source="callback", kind=f"callback_{note.status}", ref=ref, payload=dict(note.sanitized),
                                      raw_sha256=raw_sha, signature_state="valid", dedupe_key=key, payment_id=pid)
    if not created:
        prior = (await db.execute(select(PaymentEvent.outcome).where(PaymentEvent.id == eid))).scalar_one()
        if prior is not None:                                   # an already-processed replay (a concurrent twin won): nothing to do
            await db.commit()
            return {"outcome": "duplicate"}
    outcome = await apply_status(db, pid, st, event_id=eid, signature_valid=True, actor_type="gateway")
    await _set_outcome(db, eid, outcome)
    # The server-to-server query is AUTHORITATIVE (already applied above); a callback that DISAGREES with it is recorded as its own event so the
    # discrepancy stays visible - it never changes the outcome.
    differs = note.status != st.status or (note.amount is not None and st.amount is not None and note.amount != st.amount) \
        or (note.currency and st.currency and note.currency != st.currency)
    if differs:
        mid, fresh = await record_event(db, gateway_code=gw.code, source="callback", kind="callback_mismatch", ref=ref,
                                        payload={"callback_status": note.status, "query_status": st.status, "callback_amount": str(note.amount) if note.amount is not None else None,
                                                 "query_amount": str(st.amount) if st.amount is not None else None}, raw_sha256=raw_sha, signature_state="valid",
                                        dedupe_key=_sha(gw.code, "mismatch", ref, raw_sha), payment_id=pid)
        if fresh:
            await _set_outcome(db, mid, "query_authoritative")
            audit(db, None, "payment.callback_mismatch", "payment", pid, new={"callback_status": note.status, "query_status": st.status}, actor_kind="SYSTEM")
    await db.commit()
    return {"outcome": outcome}


async def fetch_status(db: AsyncSession, payment_id, *, source: str = "system") -> tuple[Payment, GatewayStatus]:
    """The gateway half of a verification: NO row lock is held. Raises `GatewayUnavailable` (nothing changed) when the gateway gave no usable
    answer, HTTPException 404/503 for a payment that cannot be verified here."""
    p0 = (await db.execute(select(Payment).where(Payment.id == payment_id))).scalar_one_or_none()
    if p0 is None or p0.method != "online":
        raise HTTPException(404, "Online payment not found.")
    if p0.is_simulated and not simulator_allowed():
        raise HTTPException(503, "The payment simulator is not available in this environment.")
    try:
        gw = get_gateway(p0.gateway_code)
    except GatewayNotConfigured:
        raise HTTPException(503, "The payment gateway is not available.")
    try:
        st = await gateway_client.query_status(gw, p0.merchant_order_ref, payment_id=p0.id, source=source)
    except GatewayError as exc:
        raise GatewayUnavailable(exc.kind)
    return p0, st


async def verify_payment(db: AsyncSession, payment_id, *, event_id=None, signature_valid: Optional[bool] = None, actor_type: str = "system") -> str:
    """Ask the gateway for the AUTHORITATIVE status and apply it (does not commit). Returns an outcome label."""
    _p0, st = await fetch_status(db, payment_id, source=actor_type)
    return await apply_status(db, payment_id, st, event_id=event_id, signature_valid=signature_valid, actor_type=actor_type)


async def _adjudicated(db: AsyncSession, payment_id) -> bool:
    """True when an ADMINISTRATOR has already resolved this payment out of review (needs_review -> failed / cancelled). Called under the
    payment's row lock, so it cannot race with the administrator's own resolution (which takes the same lock)."""
    return (await db.execute(select(PaymentStatusHistory.id).where(
        PaymentStatusHistory.payment_id == payment_id, PaymentStatusHistory.from_status == "needs_review",
        PaymentStatusHistory.actor_type == "admin", PaymentStatusHistory.to_status.in_(("failed", "cancelled"))).limit(1))).first() is not None


async def _to_review(db: AsyncSession, p: Payment, reason: str, why: str, actor_type: str, event_id, audit_reason: str) -> None:
    p.review_reason = reason
    await payments.record_transition(db, p, "needs_review", "gateway" if actor_type == "gateway" else actor_type, None, why, event_id)
    audit(db, None, "payment.needs_review", "payment", p.id, new={"reason": reason, "detail": audit_reason}, actor_kind="SYSTEM")


async def apply_status(db: AsyncSession, payment_id, st: GatewayStatus, *, event_id=None, signature_valid: Optional[bool] = None, actor_type: str = "system") -> str:
    """The locked half of a verification: apply an authoritative `GatewayStatus` to the payment (does not commit). Idempotent and
    monotonic - terminal/verified states never move backwards; contradictions go to `needs_review` with a structured reason. The answer is also
    recorded for reconciliation scheduling (`schedule.update`): what the gateway said, whether the transaction is now conclusive, when to ask next."""
    p = await payments.lock_payment(db, payment_id)
    outcome = await _apply_locked(db, p, st, event_id=event_id, signature_valid=signature_valid, actor_type=actor_type)
    if st.status == STATUS_SUCCESS and st.transaction_date is not None and p.gateway_txn_date is None:
        p.gateway_txn_date = st.transaction_date                  # recorded once (the database refuses a change): a refund request needs it
    schedule.update(p, st)
    await db.flush()
    return outcome


async def _apply_locked(db: AsyncSession, p: Payment, st: GatewayStatus, *, event_id=None, signature_valid: Optional[bool] = None, actor_type: str = "system") -> str:
    p.last_verify_attempt_at = now()
    cur = p.status
    expired = payments.is_expired(p)                           # enforced HERE, on the backend, for every caller (callback, poll, worker, admin)

    async def expire() -> str:
        await payments.record_transition(db, p, "expired", "gateway" if actor_type == "admin" else actor_type, None, "payment expired without a gateway result", event_id)
        audit(db, None, "payment.expired", "payment", p.id, new={"expires_at": p.expires_at}, actor_kind="SYSTEM")
        return "expired"

    # An in-flight payment past SAP's deadline is expired AUTOMATICALLY only when the gateway CONCLUSIVELY says the order is closed
    # (`order_closed is True`). An inconclusive answer (the gateway cannot tell, a pending authorisation, an unmapped status) never expires a payment:
    # the student waits for it to reconcile, and an administrator can expire it only with Finance & Accounts' confirmation (`payments.admin_close_in_flight`).
    if st.status == STATUS_UNKNOWN:
        if expired and cur in _IN_FLIGHT and st.order_closed is True:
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
        amount_ok = st.amount is not None and st.amount == p.amount
        currency_ok = (st.currency or "") == p.currency
        ref_conflict = False
        ref_ok = True
        if st.gateway_txn_ref:
            if p.gateway_txn_ref is not None:
                ref_ok = st.gateway_txn_ref == p.gateway_txn_ref
            else:                                              # the reference is recorded once; another payment of this gateway may not own it
                ref_conflict = (await db.execute(select(Payment.id).where(
                    Payment.gateway_code == p.gateway_code, Payment.gateway_txn_ref == st.gateway_txn_ref, Payment.id != p.id))).first() is not None
        all_ok = amount_ok and currency_ok and ref_ok and not ref_conflict
        record("accepted" if all_ok else "mismatch")
        await db.flush()
        if cur == "confirmed":
            return "duplicate_success"
        if cur == "gateway_verified":
            if not all_ok:                                     # verified earlier, but the gateway now disagrees with what was verified
                await _to_review(db, p, "gateway_contradiction", "gateway reports different amount, currency or transaction reference for a verified payment",
                                 actor_type, event_id, "contradiction after verification")
                return "contradiction"
            return "duplicate_success"
        if cur == "needs_review":
            return "already_in_review"
        if cur in _CLOSED_ONLINE and await _adjudicated(db, p.id):
            # An administrator already decided this payment (review -> failed/cancelled). A further success report - even one with a different
            # body - is NOT allowed to pull it back into review: the verification evidence recorded above and the callback event are kept,
            # the payment state is untouched, and the audit log shows the late report. (Payments nobody has adjudicated still go to review.)
            audit(db, None, "payment.callback_after_adjudication", "payment", p.id,
                  new={"status": cur, "gateway_outcome": "accepted" if all_ok else "mismatch"}, actor_kind="SYSTEM")
            return "ignored_adjudicated"
        ob_status = (await db.execute(select(FeeObligation.status).where(FeeObligation.id == p.obligation_id))).scalar_one()
        already_paid = ob_status == "paid"

        def mismatch_reason() -> str:
            return "amount_mismatch" if not amount_ok else "currency_mismatch" if not currency_ok else "transaction_reference_conflict" if ref_conflict else "transaction_reference_mismatch"

        if cur == "created":
            await payments.record_transition(db, p, "initiated", "system", None, "gateway activity before checkout was recorded", event_id)
            cur = "initiated"
        if already_paid:
            # The obligation is ALREADY PAID (another payment was confirmed): this money is never credited and never auto-refunded. It waits
            # in manual review (refund policy pending AVFU), evidence preserved.
            await _to_review(db, p, "duplicate_payment", "success reported for an obligation that was already paid", actor_type, event_id, "obligation already paid")
            return "duplicate_payment"
        if expired and cur in _IN_FLIGHT:
            # A success that arrives after the deadline is NEVER treated as an ordinary verified payment: the verification evidence above is
            # kept, nothing is credited, and an administrator decides (money may have been received).
            await _to_review(db, p, "late_success_after_expiry", "success reported after the payment expired", actor_type, event_id, "late success after expiry")
            return "late_success_after_expiry"
        if cur in _CLOSED_ONLINE:
            await _to_review(db, p, "late_success_after_close", "success reported after the payment was closed", actor_type, event_id, "late success")
            return "late_success_review"
        if not all_ok:
            await _to_review(db, p, mismatch_reason(), "gateway amount, currency or transaction reference differs from the payment", actor_type, event_id, "mismatch")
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
        if cur in _IN_FLIGHT:
            await payments.record_transition(db, p, target, "gateway" if actor_type == "admin" else actor_type, None, f"gateway reports {st.status}", event_id)
            return target
        if cur == "gateway_verified":
            await _to_review(db, p, "gateway_contradiction", f"gateway now reports {st.status} for a verified payment", actor_type, event_id, f"gateway now reports {st.status}")
            return "contradiction"
        return "ignored_stale"

    if st.status == STATUS_PENDING:
        if expired and cur in _IN_FLIGHT and st.order_closed is True:
            return await expire()
        if st.no_transaction:
            # The gateway has no transaction for the order: nobody has paid or tried. Nothing changes (an `initiated` payment stays `initiated`, so the student can still cancel it)
            # until the payment's closing time - the later of SAP's deadline and the gateway's order validity - when the order can no longer take a payment: then it expires.
            # A transaction that shows up afterwards is still found by reconciliation and goes to review as any late success does.
            closes = schedule.closes_at(p)
            if cur in _IN_FLIGHT and closes is not None and now() >= closes:
                return await expire()
            await db.flush()
            return "pending_no_transaction"
        if st.attempt_failed:
            # The gateway says the LATEST attempt failed but cannot say the order is closed (BillDesk can accept another attempt on the same order), so the payment
            # is NOT failed yet: a later success must still verify normally. It is closed as failed only once its own closing time has passed - the later of SAP's
            # deadline (which already includes the gateway's order validity plus a margin) and the gateway's own validity - and the gateway STILL reports the failure.
            # It stays `initiated` (never moved to `pending`), so the student can still cancel it; a success after any closure goes to review as always.
            closes = schedule.closes_at(p)
            if cur in _IN_FLIGHT and closes is not None and now() >= closes:
                record("not_success")
                await db.flush()
                await payments.record_transition(db, p, "failed", "gateway" if actor_type == "admin" else actor_type, None,
                                                 "gateway reported a failed attempt and the order's validity has ended", event_id)
                return "failed"
            await db.flush()
            return "pending_after_failed_attempt"
        if cur == "initiated":
            await payments.record_transition(db, p, "pending", actor_type, None, "gateway reports pending", event_id)
            return "pending"
        await db.flush()
        return "ignored_stale" if cur != "pending" else "still_pending"
    await db.flush()
    return "ignored"


async def verify_on_demand(db: AsyncSession, payment_id, actor_type: str = "system", force: bool = False, states=_IN_FLIGHT) -> Optional[str]:
    """Re-verify an online payment (student status poll, browser return, expiry worker, reconciliation, admin button). Only payments whose
    status is in `states` (default: in flight) are touched. Rate limited unless forced. Commits. Returns the outcome, or None when
    skipped. Raises `GatewayUnavailable` when the gateway gave no usable answer (nothing changed)."""
    p = (await db.execute(select(Payment).where(Payment.id == payment_id))).scalar_one_or_none()
    if p is None or p.method != "online" or p.status not in states:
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
