"""Payments: initiation (online / offline), cancellation / expiry, status transitions, and the ADMINISTRATOR'S payment confirmation.

Three separate concepts (never conflate them):
  * fee obligation  - what the student owes (`obligations.py`);
  * payment         - one attempt / claim to pay it (this module). FULL payment only; one OPEN payment per obligation;
  * admission       - the administrative outcome (`admission.py`).

A payment becomes `confirmed` ONLY through `confirm_payment_core`, called by a SAP administrator's action: for ONLINE payments after the
payment reached `gateway_verified` (authoritative server-side verification, see `verification.py`), for OFFLINE payments inside the
administrator's single verify-and-confirm action (`evidence.review`). Confirmation marks the obligation paid and moves the admission to
`awaiting_confirmation` (when clearance is approved) — it never completes the admission.

EXPIRY (online payments): `expires_at` is set from the explicit SAP_PAYMENT_EXPIRY_MINUTES (no silent default outside development/test) and is
ENFORCED by the backend: `verification.verify_payment` expires an unresolved payment past its deadline and routes a LATE success to
`needs_review` (never `gateway_verified`); `confirm_online` refuses a payment that was not verified within its window; initiation first
resolves stale open payments; `expiry.py` + the expiry worker do the same in bulk. A payment held in `needs_review` blocks a new payment
(the money may have been received) until an administrator resolves it. Recovery: the student may cancel before the gateway acknowledged
the payment; an administrator may expire/cancel any unresolved in-flight payment with a mandatory remark.

Lock order (everywhere): payment -> fee obligation -> clearance case -> admission -> student's current progression."""
import re
import uuid
from datetime import timedelta
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.sap import admission as adm_svc
from app.core.sap import clearance, finance_requests
from app.core.sap.common import need_remark, now
from app.core.sap.gateways import client as gateway_client
from app.core.sap.gateways import get_gateway
from app.core.sap.gateways.base import CheckoutInstruction, CheckoutRequest, GatewayError, GatewayNotConfigured, GatewayRejected
from app.core.sap.sap_audit import audit
from app.models.sap import (
    ADMISSION_TERMINAL, DUPLICATE_REVIEW_REASONS, OPEN_PAYMENT_STATUSES, FeeObligation, GatewayVerification, Payment, PaymentConfirmation,
    PaymentStatusHistory, SemesterAdmission,
)

_KEY_RE = re.compile(r"^[A-Za-z0-9_.:\-]{8,100}$")
_IN_FLIGHT_ONLINE = ("created", "initiated", "pending")
# A payment in one of these blocks a NEW payment for the obligation. `needs_review` is blocked by the service (not the unique index, which
# must still let a late success on an old attempt move into review while a newer attempt is open).
_BLOCKS_NEW_PAYMENT = OPEN_PAYMENT_STATUSES + ("needs_review",)


async def lock_payment(db: AsyncSession, payment_id) -> Payment:
    p = (await db.execute(select(Payment).where(Payment.id == payment_id).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if not p:
        raise HTTPException(404, "Payment not found.")
    return p


async def record_transition(db: AsyncSession, payment: Payment, to: str, actor_type: str, actor_id=None, reason: Optional[str] = None, event_id=None,
                            finance_request_id=None) -> None:
    """Move a (locked) payment to `to`, with a history row. The database validates the transition (migrations 0058/0059); an ADMINISTRATOR's manual
    expiry of an unresolved online payment must cite the consumed Finance & Accounts confirmation (`finance_request_id`, migration 0064)."""
    if to in ("expired", "cancelled"):                       # declares WHO closes the payment, for the payment-row guard (migration 0065); an administrator declares nothing it accepts
        basis = "admin" if actor_type == "admin" else ("student" if actor_type == "student" and to == "cancelled" else "system")
        await db.execute(text("SELECT set_config('sap.close_basis', :b, true)"), {"b": basis})
    db.add(PaymentStatusHistory(payment_id=payment.id, from_status=payment.status, to_status=to, actor_type=actor_type, actor_id=actor_id, reason=reason,
                                event_id=event_id, finance_request_id=finance_request_id))
    payment.status = to
    payment.version = (payment.version or 1) + 1
    await db.flush()


def is_expired(p: Payment, at=None) -> bool:
    return p.expires_at is not None and (at or now()) >= p.expires_at


def _check_key(key: Optional[str]) -> str:
    if not key or not _KEY_RE.match(key):
        raise HTTPException(422, "An Idempotency-Key header (8-100 characters: letters, digits, _ . : -) is required.")
    return key


def _gateway_or_503():
    try:
        return get_gateway()
    except GatewayNotConfigured:
        raise HTTPException(503, "Online payment is not available. Please use the offline payment option or contact the administrator.")


def _expiry_minutes_or_503() -> int:
    minutes = settings.sap_payment_expiry_minutes
    if minutes is None:
        raise HTTPException(503, "Online payment is not available: the payment expiry period has not been configured.")
    return minutes


async def _checked_obligation(db: AsyncSession, student, obligation_id) -> tuple[FeeObligation, SemesterAdmission]:
    ob = (await db.execute(select(FeeObligation).where(FeeObligation.id == obligation_id).with_for_update())).scalar_one_or_none()
    if not ob or ob.student_id != student.id:
        raise HTTPException(404, "Fee obligation not found.")
    adm = (await db.execute(select(SemesterAdmission).where(SemesterAdmission.id == ob.admission_id))).scalar_one()
    return ob, adm


async def _require_payable(db: AsyncSession, ob: FeeObligation, adm: SemesterAdmission) -> None:
    if ob.status != "issued":
        raise HTTPException(409, "This fee has already been paid or is no longer payable.")
    if adm.status in ADMISSION_TERMINAL or adm.status == "needs_review":
        raise HTTPException(409, "This admission is closed.")
    if not await clearance.is_approved(db, adm.id):
        raise HTTPException(409, "Your clearance form must be approved before the fee can be paid.")


async def _existing_or_open(db: AsyncSession, ob: FeeObligation, key: str, method: str) -> Optional[Payment]:
    same = (await db.execute(select(Payment).where(Payment.obligation_id == ob.id, Payment.idempotency_key == key))).scalar_one_or_none()
    if same is not None:
        if same.method != method:
            raise HTTPException(409, "That idempotency key was already used for a different payment method.")
        return same
    return None


async def _assert_no_open(db: AsyncSession, ob: FeeObligation) -> None:
    rows = (await db.execute(select(Payment.status, Payment.method, Payment.expires_at).where(Payment.obligation_id == ob.id, Payment.status.in_(_BLOCKS_NEW_PAYMENT)))).all()
    if any(r[0] == "needs_review" for r in rows):
        raise HTTPException(409, "A payment for this fee is being reviewed by an administrator. It must be resolved before another payment can start.")
    if any(r[0] in _IN_FLIGHT_ONLINE and r[1] == "online" and r[2] is not None and r[2] <= now() for r in rows):
        # Past its deadline but NOT resolved: the gateway has not conclusively said the order is closed (or could not be asked). The student waits -
        # starting another payment now could pay the fee twice.
        raise HTTPException(409, "Your previous online payment is still waiting for the payment gateway to confirm its status. Please wait for it to be "
                                 "resolved before starting another payment; it will be checked automatically.")
    if rows:
        raise HTTPException(409, "A payment for this fee is already open. Complete or cancel it first (full payment only).")


async def _stale_online_ids(db: AsyncSession, obligation_id) -> list:
    return list((await db.execute(select(Payment.id).where(
        Payment.obligation_id == obligation_id, Payment.method == "online", Payment.status.in_(_IN_FLIGHT_ONLINE), Payment.expires_at.is_not(None), Payment.expires_at <= now(),
    ))).scalars().all())


async def initiate_online(db: AsyncSession, student, obligation_id, key: Optional[str], device: Optional[dict] = None) -> tuple[Payment, Optional[CheckoutInstruction], bool]:
    """Returns (payment, checkout instruction | None on an idempotent replay, created). COMMITS internally in short steps so no row lock is
    held while the gateway is called. Stale (expired) in-flight attempts are resolved first so an abandoned attempt never blocks the student."""
    from app.core.sap import expiry
    key = _check_key(key)
    gw = _gateway_or_503()
    minutes = _expiry_minutes_or_503()
    for attempt in (1, 2):
        ob, adm = await _checked_obligation(db, student, obligation_id)
        existing = await _existing_or_open(db, ob, key, "online")
        if existing:
            await db.commit()                  # nothing changed; releases the obligation lock (attributes stay loaded: expire_on_commit=False)
            return existing, None, False
        stale = await _stale_online_ids(db, ob.id) if attempt == 1 else []
        if not stale:
            break
        await db.commit()                      # release the lock; resolving may query the gateway (late success -> needs_review, else expired)
        for pid in stale:
            await expiry.resolve_expired(db, pid)
    await _require_payable(db, ob, adm)
    await _assert_no_open(db, ob)
    try:                                                                   # BEFORE any payment row exists: an unsupported device creates no attempt
        gw.check_device(**(device or {}))
    except GatewayRejected:
        raise HTTPException(422, "Online payment cannot be started from this device or network connection (an IPv4 address and a browser identification are "
                                 "required). Please try another network or browser, or use an offline payment.")
    prefix = "SIM-" if gw.is_simulated else "SAP-"
    p = Payment(
        obligation_id=ob.id, student_id=student.id, method="online", status="created", gateway_code=gw.code, is_simulated=gw.is_simulated,
        merchant_order_ref=prefix + uuid.uuid4().hex, idempotency_key=key, amount=ob.total_amount, currency=ob.currency,
        expires_at=now() + timedelta(minutes=minutes),
    )
    db.add(p)
    await db.flush()
    db.add(PaymentStatusHistory(payment_id=p.id, from_status=None, to_status="created", actor_type="student", actor_id=student.id, reason="online payment requested"))
    audit(db, student, "payment.initiate", "payment", p.id, new={"method": "online", "amount": p.amount, "ref": p.merchant_order_ref, "gateway": gw.code, "expires_at": p.expires_at}, actor_kind="STUDENT")
    await db.commit()                                                      # step 1: the payment exists; obligation lock released

    base = settings.SAP_PUBLIC_API_URL.rstrip("/")
    try:                                                                   # step 2: gateway call, no locks held
        instruction = await gateway_client.create_checkout(gw, CheckoutRequest(       # timeout, NEVER retried (a retry could create a second order)
            merchant_order_ref=p.merchant_order_ref, amount=p.amount, currency=p.currency, description="AVFU semester fee",
            return_url=f"{base}/api/v1/sap/payments/return/{gw.code}?ref={p.merchant_order_ref}",
            callback_url=f"{base}/api/v1/sap/payments/callback/{gw.code}", valid_until=p.expires_at, **(device or {})), payment_id=p.id)
    except GatewayError:
        locked = await lock_payment(db, p.id)
        if locked.status == "created":                                     # never overwrite a state set by a cancel/callback meanwhile
            await record_transition(db, locked, "failed", "system", reason="could not create the gateway checkout")
        await db.commit()
        raise HTTPException(502, "The payment gateway could not start the payment. Please try again.")
    locked = await lock_payment(db, p.id)                                  # step 3: record `initiated` — without resurrecting or regressing
    if instruction.gateway_order_ref and locked.gateway_order_ref is None:   # the gateway's own order id / validity (recorded once)
        locked.gateway_order_ref = instruction.gateway_order_ref[:64]
    if instruction.valid_until is not None and locked.gateway_valid_until is None:
        locked.gateway_valid_until = instruction.valid_until
    if locked.status == "created":
        await record_transition(db, locked, "initiated", "system", reason="gateway checkout created")
        locked.initiated_at = now()
    elif locked.status in ("cancelled", "failed", "expired"):
        await db.commit()                                                  # the payment was closed between the steps: do not send the student on
        raise HTTPException(409, "This payment was cancelled or closed before it could be started. Please start a new payment if one is still needed.")
    elif locked.initiated_at is None:                                      # a gateway callback already moved it on (e.g. verified): keep that state
        locked.initiated_at = now()
    await db.commit()
    return locked, instruction, True


async def initiate_offline(db: AsyncSession, student, obligation_id, key: Optional[str]) -> tuple[Payment, bool]:
    key = _check_key(key)
    ob, adm = await _checked_obligation(db, student, obligation_id)
    existing = await _existing_or_open(db, ob, key, "offline")
    if existing:
        return existing, False
    await _require_payable(db, ob, adm)
    await _assert_no_open(db, ob)
    p = Payment(obligation_id=ob.id, student_id=student.id, method="offline", status="awaiting_evidence", gateway_code=None, is_simulated=False,
                merchant_order_ref="OFF-" + uuid.uuid4().hex, idempotency_key=key, amount=ob.total_amount, currency=ob.currency)
    db.add(p)
    await db.flush()
    db.add(PaymentStatusHistory(payment_id=p.id, from_status=None, to_status="awaiting_evidence", actor_type="student", actor_id=student.id, reason="offline payment declared"))
    audit(db, student, "payment.initiate", "payment", p.id, new={"method": "offline", "amount": p.amount, "ref": p.merchant_order_ref}, actor_kind="STUDENT")
    return p, True


def student_can_cancel(p: Payment) -> bool:
    """What the student UI may offer (the server re-checks on the action): before any proof/gateway acknowledgement."""
    return p.status in ("created", "awaiting_evidence") or (p.method == "online" and p.status == "initiated")


async def cancel(db: AsyncSession, student, payment_id) -> Payment:
    """A student may cancel a payment only BEFORE it was acknowledged/verified: an offline claim awaiting proof, or an online payment that is
    `created`, or `initiated` while the gateway still reports nothing but an unpaid order. For `initiated` the gateway is asked first, outside
    any row lock: a real outcome (success / failed / cancelled) is applied through the normal verification path and the cancellation is
    refused; an unpaid ("pending"/unknown) order may be cancelled. If the gateway cannot be asked the cancellation is refused (503), never
    guessed. A success that still arrives after a cancellation is never lost: it goes to `needs_review`."""
    from app.core.sap import verification
    p = await lock_payment(db, payment_id)
    if p.student_id != student.id:
        raise HTTPException(404, "Payment not found.")
    if p.status in ("created", "awaiting_evidence"):
        await record_transition(db, p, "cancelled", "student", student.id, "cancelled by the student")
    elif p.method == "online" and p.status == "initiated":
        pid, ref, code = p.id, p.merchant_order_ref, p.gateway_code
        await db.commit()                                                  # release the lock before asking the gateway
        try:
            st = await gateway_client.query_status(get_gateway(code), ref, payment_id=pid, source="student")
        except (GatewayError, HTTPException):
            raise HTTPException(503, "The payment gateway could not be reached, so the payment cannot be cancelled right now. Please try again.")
        if st.status in ("success", "failed", "cancelled"):
            await verification.verify_on_demand(db, pid, "student", force=True)     # apply the real outcome (late success -> verified/review)
            raise HTTPException(409, "The gateway has already reported on this payment, so it can no longer be cancelled by you.")
        p = await lock_payment(db, pid)
        if p.status != "initiated":
            raise HTTPException(409, "The payment changed while it was being cancelled, so it can no longer be cancelled by you.")
        await record_transition(db, p, "cancelled", "student", student.id, "cancelled by the student before the gateway acknowledged it")
    else:
        raise HTTPException(409, "This payment can no longer be cancelled by you.")
    audit(db, student, "payment.cancel", "payment", p.id, new={"status": "cancelled"}, actor_kind="STUDENT")
    return p


async def admin_close_in_flight(db: AsyncSession, admin, payment_id, action: str, remark: Optional[str], finance_request_id=None) -> Payment:
    """SAP Administrator: EXPIRE or CANCEL an unresolved in-flight payment (an online payment `created`/`initiated`/`pending`, or an offline
    claim still `awaiting_evidence`). The remark is mandatory and the action is audited. An online payment is first checked with the gateway
    (outside any row lock): if the gateway reports success the payment is routed to verification/review instead and the action is refused.
    A confirmed (or verified, or under-review) payment is never touched by this action.

    MANUAL EXPIRY of an unresolved ONLINE payment (SAP Phase 4): the gateway could not conclusively say the order is closed, so the expiry is allowed
    ONLY with a Finance & Accounts confirmation (`finance_request_id`: raised by SAP Admin, approved by Finance, bound to THIS payment and its
    state, consumed exactly once here). Enforced here AND by the database (history guard 0064). The payment keeps being tracked by reconciliation
    (`gateway_conclusive` stays false), so a late success is still found and routed to review; nothing is discarded. (AVFU confirmed that a manual CANCEL of an
    unresolved online payment needs the same Finance confirmation - a `cancellation_confirmation`; an offline claim is unchanged.)"""
    from app.core.sap import verification
    if action not in ("expire", "cancel"):
        raise HTTPException(422, "Action must be 'expire' or 'cancel'.")
    remark = need_remark(remark, "A remark")
    p0 = (await db.execute(select(Payment).where(Payment.id == payment_id))).scalar_one_or_none()
    if p0 is None:
        raise HTTPException(404, "Payment not found.")
    if p0.method == "online" and p0.status in _IN_FLIGHT_ONLINE:
        await db.rollback()
        try:
            await verification.verify_on_demand(db, payment_id, "admin", force=True)
        except HTTPException:
            await db.rollback()                                            # gateway unavailable: the administrator's decision still stands
        await db.refresh(admin)                                            # the rollback expired the caller's user object
    p = await lock_payment(db, payment_id)
    online_ok = p.method == "online" and p.status in _IN_FLIGHT_ONLINE
    offline_ok = p.method == "offline" and p.status == "awaiting_evidence"
    if not (online_ok or offline_ok):
        raise HTTPException(409, f"This payment cannot be {action}d (status: {p.status}). Confirmed, verified and under-review payments are resolved through their own workflows.")
    target = "expired" if (action == "expire" and p.method == "online") else "cancelled"
    fin = None
    if p.method == "online":                                               # expiring OR cancelling an unresolved online payment (AVFU): Finance first
        if finance_request_id is None:
            raise HTTPException(409, f"Manually {action}ing an unresolved online payment needs Finance & Accounts' confirmation first: request it, wait for "
                                     "Finance to approve it, then repeat this action with that request.")
        fin = await finance_requests.consume_close(db, admin, p, finance_request_id, action)
    await record_transition(db, p, target, "admin", admin.id, remark, finance_request_id=fin.id if fin else None)
    if fin is not None:
        p.gateway_conclusive, p.next_reconcile_at = False, now()             # keep tracking: a late success must still be detected
    audit(db, admin, f"payment.{action}", "payment", p.id, new={"status": target}, meta={"remark": remark, "finance_request_id": str(fin.id) if fin else None})
    return p


async def system_cancel_open(db: AsyncSession, obligation_id, reason: str) -> None:
    """Cancel payments that never reached the gateway / review (used when an admission is closed)."""
    for p in (await db.execute(select(Payment).where(Payment.obligation_id == obligation_id, Payment.status.in_(("created", "awaiting_evidence"))).with_for_update())).scalars().all():
        await record_transition(db, p, "cancelled", "system", None, reason)


async def confirm_payment_core(db: AsyncSession, admin, payment: Payment, *, basis: str, verification_id=None, evidence_id=None, remark: Optional[str] = None) -> PaymentConfirmation:
    """The ONLY path to `confirmed`. `payment` must already be locked by the caller (payment -> obligation -> admission lock order).
    Writes the confirmation, confirms the payment, marks the obligation paid and re-projects the admission status."""
    ob = (await db.execute(select(FeeObligation).where(FeeObligation.id == payment.obligation_id).with_for_update())).scalar_one()
    if ob.status != "issued":
        raise HTTPException(409, "The obligation is not payable.")
    if payment.amount != ob.total_amount or payment.currency != ob.currency:
        raise HTTPException(409, "The payment amount or currency does not match the obligation.")
    conf = PaymentConfirmation(payment_id=payment.id, obligation_id=ob.id, confirmed_by=admin.id, basis=basis,
                               verification_id=verification_id, evidence_id=evidence_id, remark=(remark or None))
    db.add(conf)
    await db.flush()
    await record_transition(db, payment, "confirmed", "admin", admin.id, f"confirmed by administrator ({basis})")
    payment.confirmed_at = conf.confirmed_at or now()
    ob.status, ob.paid_at = "paid", now()
    await db.flush()
    # Any OTHER payment of this obligation that is held in review is now, by definition, money received for an obligation that is already
    # paid: record that structured reason (never a state change, never a credit or refund - AVFU's refund policy is pending).
    marked = (await db.execute(
        update(Payment).where(Payment.obligation_id == ob.id, Payment.id != payment.id, Payment.status == "needs_review")
        .values(review_reason="obligation_already_paid").execution_options(synchronize_session=False))).rowcount
    if marked:
        audit(db, admin, "payment.duplicate_flagged", "payment", payment.id, new={"obligation_id": ob.id, "other_payments_held": marked})
    adm =(await db.execute(select(SemesterAdmission).where(SemesterAdmission.id == ob.admission_id).with_for_update())).scalar_one()
    await adm_svc.recompute_status(db, adm)
    audit(db, admin, "payment.confirm", "payment", payment.id, new={"basis": basis, "amount": payment.amount, "obligation_id": ob.id, "admission_status": adm.status})
    return conf


async def confirm_online(db: AsyncSession, admin, payment_id, remark: Optional[str] = None) -> tuple[Payment, bool]:
    """The administrator confirms an ONLINE payment that the server has already verified authoritatively. Idempotent. A payment that was NOT
    verified within its expiry window is refused (verification after expiry routes to `needs_review`; this is the defence in depth)."""
    p = await lock_payment(db, payment_id)
    if p.status == "confirmed":
        return p, True
    if p.method != "online" or p.status != "gateway_verified":
        raise HTTPException(409, "Only a gateway-verified online payment can be confirmed.")
    if p.expires_at is not None and (p.verified_at is None or p.verified_at > p.expires_at):
        raise HTTPException(409, "This payment was not verified within its expiry window; it must be resolved through administrator review.")
    v = (await db.execute(
        select(GatewayVerification).where(GatewayVerification.payment_id == p.id, GatewayVerification.outcome == "accepted")
        .order_by(GatewayVerification.verified_at.desc()).limit(1)
    )).scalar_one_or_none()
    if v is None:
        raise HTTPException(409, "There is no accepted gateway verification for this payment.")
    await confirm_payment_core(db, admin, p, basis="gateway_verification", verification_id=v.id, remark=remark)
    return p, False


async def resolve_needs_review(db: AsyncSession, admin, payment_id, decision: str, remark: Optional[str]) -> Payment:
    """SAP Administrator's handling of a payment held for review. A remark is mandatory for EVERY decision and every one is audited.

    * `note`      - record a review note; the payment stays in review (the only decision available for a DUPLICATE payment);
    * `reinstate` - only an online payment whose latest gateway verification was accepted, whose obligation is still payable and that has no
                    competing open payment; it becomes `gateway_verified` and still needs the administrator's separate confirmation;
    * `fail` / `cancel` - close the payment as failed / cancelled.

    DUPLICATE payments (reason `duplicate_payment` / `obligation_already_paid`, or ANY payment whose obligation is already paid) are
    money received for an obligation that another payment already settled. AVFU has not decided how such money is returned, so the
    system neither credits it, nor refunds it, nor lets an administrator label it failed/cancelled (that would misdescribe money that
    was received): it stays in review, evidence preserved, with administrator notes, until the approved refund/reversal workflow exists."""
    remark = need_remark(remark, "A remark")
    if decision not in ("note", "reinstate", "fail", "cancel"):
        raise HTTPException(422, "Decision must be note, reinstate, fail or cancel.")
    p = await lock_payment(db, payment_id)
    if p.status != "needs_review":
        raise HTTPException(409, "The payment is not awaiting review.")
    ob_status = (await db.execute(select(FeeObligation.status).where(FeeObligation.id == p.obligation_id))).scalar_one()
    duplicate = p.review_reason in DUPLICATE_REVIEW_REASONS or ob_status == "paid"
    if decision == "note":
        audit(db, admin, "payment.review_note", "payment", p.id, new={"status": p.status, "review_reason": p.review_reason}, meta={"remark": remark})
        return p
    if duplicate:
        raise HTTPException(409, "This payment was received for a fee that is already paid. It stays in manual review until AVFU's refund/reversal "
                                 "policy is in place; it cannot be reinstated, failed or cancelled. Add a review note instead.")
    if decision == "reinstate":
        v = (await db.execute(select(GatewayVerification).where(GatewayVerification.payment_id == p.id).order_by(GatewayVerification.verified_at.desc()).limit(1))).scalar_one_or_none()
        if p.method != "online" or v is None or v.outcome != "accepted":
            raise HTTPException(409, "Only an online payment whose latest gateway verification was accepted can be reinstated.")
        if ob_status != "issued":
            raise HTTPException(409, "The fee is no longer payable, so this payment cannot be reinstated.")
        competing = (await db.execute(select(Payment.id).where(Payment.obligation_id == p.obligation_id, Payment.id != p.id, Payment.status.in_(OPEN_PAYMENT_STATUSES)))).first()
        if competing:
            raise HTTPException(409, "Another payment for this fee is open; resolve it before reinstating this one.")
        await record_transition(db, p, "gateway_verified", "admin", admin.id, remark)
        p.verified_at = now()                                              # the administrator's reinstatement is the (explicit) verification
        p.expires_at = None                                                # a reviewed, reinstated payment is no longer subject to the attempt deadline
    else:
        await record_transition(db, p, "failed" if decision == "fail" else "cancelled", "admin", admin.id, remark)
    audit(db, admin, "payment.resolve_review", "payment", p.id, new={"decision": decision, "status": p.status, "review_reason": p.review_reason}, meta={"remark": remark})
    return p
