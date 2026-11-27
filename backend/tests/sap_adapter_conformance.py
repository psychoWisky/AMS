"""Gateway ADAPTER CONFORMANCE checks - independent of any particular gateway, so a future real adapter (e.g. BillDesk, once AVFU supplies
the official documentation and credentials) can be run through exactly the same contract before it is trusted.

`check_adapter_contract(gw, known_order_ref=None)` verifies what the rest of SAP relies on:
  * identity: a `PaymentGateway` with a non-empty lowercase `code` and a boolean `is_simulated`;
  * `verify_callback` NEVER returns for unauthenticated / garbage input - it raises `InvalidCallback` (or `GatewayNotConfigured` for a
    non-operational stub) and nothing else, and never echoes the body in the exception;
  * `query_status` for an order it does not know returns a canonical `unknown` status or raises a `GatewayError` - never anything else;
  * for a KNOWN order the answer is a `GatewayStatus` echoing the order reference, with a canonical status and Decimal amount/currency
    shaped like money (validated by the same `client._validate` the application uses);
  * REFUNDS (SAP Phase 4): `create_refund` / `query_refund` exist; an unknown refund reference QUERIES as `not_found` (never an exception that could be
    mistaken for a failure); a non-operational adapter fails CLOSED on both.
A non-operational stub passes by failing CLOSED: every operation raises `GatewayNotConfigured`."""
from decimal import Decimal

from app.core.sap.gateways import client
from app.core.sap.gateways.base import (
    CANONICAL_STATUSES, GatewayError, GatewayNotConfigured, GatewayStatus, InvalidCallback, PaymentGateway, STATUS_UNKNOWN,
)

GARBAGE = (b"", b"{}", b"not json at all", b"\xff\xfe\x00\x01", b'{"order": "x", "status": "success"}', b"A" * 70000)


async def check_adapter_contract(gw: PaymentGateway, known_order_ref: str | None = None, *, operational: bool = True) -> list[str]:
    """Returns a list of what was verified (for the test log). Raises AssertionError on any violation."""
    done: list[str] = []
    assert isinstance(gw, PaymentGateway), "not a PaymentGateway"
    assert gw.code and gw.code == gw.code.lower() and isinstance(gw.is_simulated, bool)
    done.append("identity")
    for body in GARBAGE:
        for headers in ({}, {"x-sim-signature": "0" * 64}, {"x-signature": "forged"}):
            try:
                gw.verify_callback(body, headers, {})
            except (InvalidCallback, GatewayNotConfigured) as exc:
                assert body[:20].decode("latin-1") not in str(exc) or not body.strip(), "the exception must not echo the body"
            else:
                raise AssertionError("verify_callback accepted an unauthenticated body")
    done.append("callback authentication fails closed")
    try:
        st = await gw.query_status("NO-SUCH-ORDER-REF")
    except GatewayError:
        done.append("unknown order raises a GatewayError")
    else:
        assert isinstance(st, GatewayStatus) and st.status == STATUS_UNKNOWN, "an unknown order must be reported as unknown"
        done.append("unknown order reported as unknown")
    if not operational:
        for call in (lambda: gw.query_status("X"), lambda: gw.create_checkout(None)):
            try:
                await call()
            except GatewayNotConfigured:
                pass
            else:
                raise AssertionError("a non-operational adapter must fail closed")
        done.append("non-operational adapter fails closed")
    elif known_order_ref:
        st = await gw.query_status(known_order_ref)
        validated, outcome = client._validate(st, known_order_ref)
        assert outcome == "ok" and validated.status in CANONICAL_STATUSES, (st, outcome)
        assert st.amount is None or isinstance(st.amount, Decimal)
        done.append("known order: validated status")
    from app.core.sap.gateways.base import REFUND_NOT_FOUND, RefundRequest
    if not operational:
        for call in (lambda: gw.create_refund(RefundRequest("REF-CONFORMANCE-1", "X", "T", None, Decimal("1.00"), Decimal("1.00"), "INR")), lambda: gw.query_refund("REF-CONFORMANCE-1")):
            try:
                await call()
            except GatewayNotConfigured:
                pass
            else:
                raise AssertionError("a non-operational adapter must fail closed on refunds")
        done.append("non-operational adapter fails closed on refunds")
    else:
        res = await gw.query_refund("REF-NEVER-CREATED-0001")
        assert res.status == REFUND_NOT_FOUND, "an unknown refund reference must query as not_found"
        done.append("unknown refund reference queries as not_found")
    return done
