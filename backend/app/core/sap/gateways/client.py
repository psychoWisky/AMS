"""Guarded gateway calls: the ONE place that applies timeouts, bounded retries, response validation, trace ids and attempt logging.

Rules (they are what makes a real adapter safe to plug in):
  * every network call has a timeout (`SAP_GATEWAY_TIMEOUT_SECONDS`);
  * only READ-ONLY queries (`query_status`, `query_refund`) are retried (`SAP_GATEWAY_MAX_ATTEMPTS`, transient errors only). Checkout creation and
    REFUND CREATION are NEVER retried: a retry could create a second order or a second refund (money leaves the university);
  * every attempt - including every retry - gets a FRESH trace id (`gateways/trace.py`; BillDesk rejects a repeated BD-Traceid), bound for the
    duration of the adapter call and recorded in the attempt log;
  * whatever an adapter raises is mapped onto the `GatewayError` taxonomy; whatever it returns is validated (type, canonical status, reference
    echo, amount and currency shape) before the rest of SAP sees it;
  * every call leaves one append-only row in `ams_sap_gateway_attempts` (kind, outcome, duration, trace id - never a payload, a secret or an
    exception message), written in its OWN short transaction so it survives a rolled-back caller. Callers must not hold a lock on the payment
    row while calling (the row's foreign key would wait for it); none of ours does.
Transaction-reference consistency is checked by the caller against the payment (`verification.apply_status`)."""
import asyncio
import logging
import re
import time
from decimal import Decimal, InvalidOperation
from typing import Optional

from app.core.config import settings
from app.core.sap.gateways import trace
from app.core.sap.gateways.base import (
    CANONICAL_REFUND_STATUSES, CANONICAL_STATUSES, CheckoutInstruction, CheckoutRequest, GatewayConnectionError, GatewayError, GatewayProtocolError,
    GatewayStatus, GatewayTimeout, PaymentGateway, RefundRequest, RefundResult, STATUS_UNKNOWN, REFUND_UNKNOWN,
)

logger = logging.getLogger("sap.gateway")
_SAFE = re.compile(r"[^A-Za-z0-9_ .:\-]")


def classify(exc: BaseException) -> GatewayError:
    """Map anything an adapter may raise onto the taxonomy."""
    if isinstance(exc, GatewayError):
        return exc
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return GatewayTimeout("timeout")
    if isinstance(exc, (ConnectionError, OSError)):
        return GatewayConnectionError("connection")
    return GatewayProtocolError(type(exc).__name__)


async def record_attempt(*, kind: str, gateway_code: str, payment_id, outcome: str, error_class: Optional[str] = None, tries: int = 1,
                         duration_ms: int = 0, status_seen: Optional[str] = None, source: str = "system", trace_id: Optional[str] = None) -> None:
    """Append one attempt row in its own transaction. Never raises: logging must not break the payment flow."""
    from app.db.base import AsyncSessionLocal
    from app.models.sap import GatewayAttempt
    try:
        async with AsyncSessionLocal() as db:
            db.add(GatewayAttempt(
                payment_id=payment_id, gateway_code=gateway_code, kind=kind, outcome=outcome, error_class=error_class[:60] if error_class else None,
                tries=tries, duration_ms=duration_ms, status_seen=_SAFE.sub("", status_seen)[:40] if status_seen else None, source=source,
                trace_id=trace_id[:40] if trace_id else None))
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("could not record gateway attempt kind=%s outcome=%s", kind, outcome)


def _amount_ok(a) -> bool:
    try:
        return isinstance(a, Decimal) and a.is_finite() and a >= 0
    except InvalidOperation:
        return False


def _validate(st, ref: str) -> tuple[GatewayStatus, str]:
    """Returns (validated status, attempt outcome). Raises GatewayProtocolError for an unusable answer."""
    if not isinstance(st, GatewayStatus):
        raise GatewayProtocolError("not a GatewayStatus")
    if st.merchant_order_ref != ref:
        raise GatewayProtocolError("order reference mismatch")
    if st.amount is not None and not _amount_ok(st.amount):
        raise GatewayProtocolError("bad amount")
    if st.currency is not None and (not isinstance(st.currency, str) or len(st.currency) != 3):
        raise GatewayProtocolError("bad currency")
    if st.order_closed is not None and not isinstance(st.order_closed, bool):
        raise GatewayProtocolError("bad order_closed")
    if not isinstance(st.attempt_failed, bool) or not isinstance(st.no_transaction, bool):
        raise GatewayProtocolError("bad attempt_failed")
    if st.status not in CANONICAL_STATUSES:
        return GatewayStatus(st.merchant_order_ref, STATUS_UNKNOWN, gateway_txn_ref=st.gateway_txn_ref, amount=st.amount, currency=st.currency,
                             raw_status=st.raw_status or str(st.status), sanitized=st.sanitized, raw_sha256=st.raw_sha256,
                             transaction_date=st.transaction_date, order_closed=None), "unknown_status"
    return st, "ok"


def _validate_refund(res, merc_ref: str, *, query: bool) -> tuple[RefundResult, str]:
    """A refund answer. An unmapped status is `unknown` (never a failure); `not_found` is valid only as a QUERY answer."""
    if not isinstance(res, RefundResult):
        raise GatewayProtocolError("not a RefundResult")
    if res.merc_refund_ref_no != merc_ref:
        raise GatewayProtocolError("refund reference mismatch")
    if res.amount is not None and not _amount_ok(res.amount):
        raise GatewayProtocolError("bad amount")
    if res.status not in CANONICAL_REFUND_STATUSES or (res.status == "not_found" and not query):
        return RefundResult(res.merc_refund_ref_no, REFUND_UNKNOWN, gateway_refund_id=res.gateway_refund_id, refund_date=res.refund_date, amount=res.amount,
                            raw_status=res.raw_status or str(res.status), sanitized=res.sanitized, raw_sha256=res.raw_sha256), "unknown_status"
    return res, "ok"


async def _query(kind: str, call, validate, gw: PaymentGateway, payment_id, source: str):
    """Timeout + bounded retry for a READ-ONLY call; a fresh trace id per attempt. Raises a `GatewayError` subclass."""
    max_tries = max(1, settings.SAP_GATEWAY_MAX_ATTEMPTS)
    timeout = settings.SAP_GATEWAY_TIMEOUT_SECONDS
    t0 = time.monotonic()
    last: Optional[GatewayError] = None
    attempt, tid = 0, None
    for attempt in range(1, max_tries + 1):
        tid = trace.new_trace_id()
        try:
            with trace.bind(tid):
                res = await asyncio.wait_for(call(), timeout=timeout)
            res, outcome = validate(res)
            await record_attempt(kind=kind, gateway_code=gw.code, payment_id=payment_id, outcome=outcome, tries=attempt, source=source, trace_id=tid,
                                 duration_ms=int((time.monotonic() - t0) * 1000), status_seen=res.raw_status if outcome != "ok" else res.status)
            return res
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - everything an adapter does wrong is classified, never propagated raw
            last = classify(exc)
            if last.transient and attempt < max_tries:
                await asyncio.sleep(min(0.25 * attempt, 1.0))
                continue
            break
    assert last is not None
    await record_attempt(kind=kind, gateway_code=gw.code, payment_id=payment_id, outcome=last.kind, error_class=type(last).__name__, tries=attempt, trace_id=tid,
                         duration_ms=int((time.monotonic() - t0) * 1000), source=source, status_seen=last.detail)
    raise last


async def query_status(gw: PaymentGateway, ref: str, *, payment_id=None, source: str = "system") -> GatewayStatus:
    """Authoritative status query with timeout + bounded retry (read-only, so repeating it is harmless). Raises a `GatewayError` subclass."""
    return await _query("status_query", lambda: gw.query_status(ref), lambda st: _validate(st, ref), gw, payment_id, source)


async def query_refund(gw: PaymentGateway, merc_ref: str, *, payment_id=None, source: str = "system") -> RefundResult:
    """Authoritative refund query (Retrieve Refund): read-only, timeout + bounded retry, fresh trace id per attempt."""
    return await _query("refund_query", lambda: gw.query_refund(merc_ref), lambda r: _validate_refund(r, merc_ref, query=True), gw, payment_id, source)


async def _once(kind: str, call, gw: PaymentGateway, payment_id, source: str = "system"):
    """ONE attempt with a timeout and NO retry, with a fresh trace id. Returns (result, outcome-label-for-ok) or raises a `GatewayError`."""
    t0 = time.monotonic()
    tid = trace.new_trace_id()
    try:
        with trace.bind(tid):
            return await asyncio.wait_for(call(), timeout=settings.SAP_GATEWAY_TIMEOUT_SECONDS), tid, t0
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        err = classify(exc)
        await record_attempt(kind=kind, gateway_code=gw.code, payment_id=payment_id, outcome=err.kind, error_class=type(err).__name__, trace_id=tid,
                             duration_ms=int((time.monotonic() - t0) * 1000), source=source, status_seen=err.detail)
        raise err


async def create_checkout(gw: PaymentGateway, request: CheckoutRequest, *, payment_id=None) -> CheckoutInstruction:
    """Checkout creation: timeout, NO retry (a retry could create a second gateway order for one payment)."""
    inst, tid, t0 = await _once("checkout", lambda: gw.create_checkout(request), gw, payment_id)
    if not isinstance(inst, CheckoutInstruction):
        err = GatewayProtocolError("not a CheckoutInstruction")
        await record_attempt(kind="checkout", gateway_code=gw.code, payment_id=payment_id, outcome=err.kind, error_class=type(err).__name__, trace_id=tid,
                             duration_ms=int((time.monotonic() - t0) * 1000))
        raise err
    await record_attempt(kind="checkout", gateway_code=gw.code, payment_id=payment_id, outcome="ok", trace_id=tid, duration_ms=int((time.monotonic() - t0) * 1000))
    return inst


async def create_refund(gw: PaymentGateway, request: RefundRequest, *, payment_id=None, source: str = "finance") -> RefundResult:
    """Refund creation: timeout, NEVER retried. An exception here means the outcome is UNKNOWN (the gateway may or may not have refunded) - the
    caller must keep the refund `unknown` and resolve it with `query_refund`, never assume failure and never call this again."""
    res, tid, t0 = await _once("refund_create", lambda: gw.create_refund(request), gw, payment_id, source)
    try:
        res, outcome = _validate_refund(res, request.merc_refund_ref_no, query=False)
    except GatewayProtocolError as err:
        await record_attempt(kind="refund_create", gateway_code=gw.code, payment_id=payment_id, outcome=err.kind, error_class=type(err).__name__, trace_id=tid,
                             duration_ms=int((time.monotonic() - t0) * 1000), source=source)
        raise
    await record_attempt(kind="refund_create", gateway_code=gw.code, payment_id=payment_id, outcome=outcome, trace_id=tid, source=source,
                         duration_ms=int((time.monotonic() - t0) * 1000), status_seen=res.raw_status if outcome != "ok" else res.status)
    return res
