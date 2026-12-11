"""Local-only SIMULATED payment gateway for development and automated tests.

Never available in production (see `gateways.simulator_allowed`). Its callbacks are signed with a dev-only HMAC key so the REAL
verification path (signature check + authoritative status query) is exercised. State lives in this process only. Simulated
transactions are always flagged (`is_simulated`, `SIM-` references) and the database refuses them when `sap.environment` is
'production'. It can simulate success, failure, pending, cancellation, duplicate / delayed / out-of-order callbacks, bad
signatures, amount mismatches and missing callbacks (set the outcome but never deliver). Phase 4: it also simulates FULL REFUNDS (`refund_mode`:
'ok' | 'fail' | 'timeout_after_create' | 'timeout_before_create'), refund queries, an order the gateway cannot tell is closed (`keep_open`) and records
every trace id it was called with (`seen_trace_ids`), so tests can prove each call - and each retry - used a fresh one."""
import asyncio
import hashlib
import hmac
import json
import secrets
import threading
from datetime import datetime, timezone
from decimal import Decimal
from typing import Mapping, Optional

from app.core.config import settings
from app.core.sap.gateways import trace
from app.core.sap.gateways.base import (
    CheckoutInstruction, CheckoutRequest, GatewayRejected, GatewayStatus, GatewayNotification, InvalidCallback, PaymentGateway, RefundRequest, RefundResult,
    REFUND_FAILED, REFUND_NOT_FOUND, REFUND_SUCCESS, STATUS_CANCELLED, STATUS_FAILED, STATUS_PENDING, STATUS_SUCCESS, STATUS_UNKNOWN,
)
from app.core.sap.money import money

SIGNATURE_HEADER = "x-sim-signature"
OUTCOMES = (STATUS_SUCCESS, STATUS_FAILED, STATUS_PENDING, STATUS_CANCELLED)


class SimulatorGateway(PaymentGateway):
    code = "simulator"
    is_simulated = True

    def __init__(self) -> None:
        self._orders: dict[str, dict] = {}
        self._refunds: dict[str, dict] = {}
        self.refund_mode = "ok"
        self.refund_query_down = False
        self.seen_trace_ids: list[str] = []
        self._lock = threading.Lock()
        self._secret = (settings.SAP_SIMULATOR_SECRET or secrets.token_hex(16)).encode()

    # ── test / dev controls ────────────────────────────────────────────────────────────────────────────────────────
    def reset(self) -> None:
        with self._lock:
            self._orders.clear()
            self._refunds.clear()
            self.seen_trace_ids.clear()
            self.refund_mode = "ok"
            self.refund_query_down = False

    def has_order(self, ref: str) -> bool:
        with self._lock:
            return ref in self._orders

    def set_outcome(self, ref: str, outcome: str, *, amount: Optional[Decimal] = None, currency: Optional[str] = None) -> dict:
        if outcome not in OUTCOMES:
            raise ValueError("Unknown simulator outcome.")
        with self._lock:
            o = self._orders.get(ref)
            if o is None:
                raise KeyError(ref)
            o["status"] = outcome
            o.pop("attempt_failed", None)
            if outcome == STATUS_SUCCESS and "paid_at" not in o:
                o["paid_at"] = datetime.now(timezone.utc)
            if amount is not None:
                o["amount"] = money(amount)
            if currency is not None:
                o["currency"] = currency
            return dict(o)

    def fail_attempt(self, ref: str) -> None:
        """The latest attempt failed but the order can take another (a BillDesk `0399`): reported as `pending` with `attempt_failed`, order state unknown."""
        with self._lock:
            o = self._orders[ref]
            o["status"], o["attempt_failed"], o["hold_open"] = STATUS_PENDING, True, True

    def keep_open(self, ref: str, value: bool = True) -> None:
        """Make the simulated gateway unable to say the order is closed (`order_closed=False`): an INCONCLUSIVE answer."""
        with self._lock:
            self._orders[ref]["hold_open"] = value

    def _seen(self) -> None:
        tid = trace.current()
        if tid is not None:
            self.seen_trace_ids.append(tid)

    def sign(self, body: bytes) -> str:
        return hmac.new(self._secret, body, hashlib.sha256).hexdigest()

    def build_callback(self, ref: str, *, bad_signature: bool = False, status: Optional[str] = None,
                       amount: Optional[Decimal] = None) -> tuple[bytes, dict]:
        """A callback for the order's CURRENT simulated state (or an explicit status / amount override), signed (or deliberately not)."""
        with self._lock:
            o = dict(self._orders[ref])
        body = json.dumps({
            "order": ref, "txn": o["txn"], "status": status or o["status"],
            "amount": f"{money(amount if amount is not None else o['amount'])}", "currency": o["currency"],
            "ts": datetime.now(timezone.utc).isoformat(),
        }, sort_keys=True).encode()
        sig = self.sign(body)
        if bad_signature:
            sig = "0" * len(sig)
        return body, {SIGNATURE_HEADER: sig, "content-type": "application/json"}

    # ── gateway interface ──────────────────────────────────────────────────────────────────────────────────────────
    async def create_checkout(self, request: CheckoutRequest) -> CheckoutInstruction:
        self._seen()
        order_ref = "SIMORD" + secrets.token_hex(6)
        with self._lock:
            self._orders[request.merchant_order_ref] = {
                "status": STATUS_PENDING, "amount": money(request.amount), "currency": request.currency,
                "txn": "SIMTXN" + secrets.token_hex(8), "order_ref": order_ref, "valid_until": request.valid_until,
            }
        return CheckoutInstruction(kind="simulator", url=None, fields={"merchant_order_ref": request.merchant_order_ref},
                                   gateway_order_ref=order_ref, valid_until=request.valid_until)

    def verify_callback(self, raw_body: bytes, headers: Mapping[str, str], query: Mapping[str, str]) -> GatewayNotification:
        supplied = (headers.get(SIGNATURE_HEADER) or "").strip()
        if not supplied or not hmac.compare_digest(supplied, self.sign(raw_body)):
            raise InvalidCallback("signature")
        try:
            d = json.loads(raw_body)
            status = str(d["status"])
            return GatewayNotification(
                merchant_order_ref=str(d["order"]), gateway_txn_ref=d.get("txn"),
                status=status if status in (STATUS_SUCCESS, STATUS_FAILED, STATUS_PENDING, STATUS_CANCELLED) else STATUS_UNKNOWN,
                amount=money(d["amount"]), currency=str(d.get("currency") or ""), raw_status=status,
                sanitized={"order": d["order"], "txn": d.get("txn"), "status": status, "amount": str(d["amount"]), "currency": d.get("currency")},
            )
        except (ValueError, KeyError, TypeError):
            raise InvalidCallback("body")

    async def query_status(self, merchant_order_ref: str) -> GatewayStatus:
        self._seen()
        with self._lock:
            o = self._orders.get(merchant_order_ref)
            o = dict(o) if o else None
        if o is None:                                       # the gateway has no such order: it can certainly not be paid
            return GatewayStatus(merchant_order_ref, STATUS_UNKNOWN, raw_status="no such order", order_closed=True)
        payload = {"order": merchant_order_ref, "status": o["status"], "amount": str(o["amount"]), "currency": o["currency"], "txn": o["txn"]}
        # An unpaid / failed / cancelled simulated order is "closed" (the simulated gateway has no payment in progress) unless a test says it
        # cannot tell (`keep_open`). A successful one is simply paid: nothing to close.
        closed = None if o["status"] == STATUS_SUCCESS else (False if o.get("hold_open") else True)
        return GatewayStatus(
            merchant_order_ref, o["status"], gateway_txn_ref=o["txn"], amount=o["amount"], currency=o["currency"], raw_status=o["status"],
            sanitized=payload, raw_sha256=hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest(),
            transaction_date=o.get("paid_at"), order_closed=closed, attempt_failed=bool(o.get("attempt_failed")),
        )

    # ── refunds ────────────────────────────────────────────────────────────────────────────────────────────────────
    def _refund_result(self, ref: str, r: dict) -> RefundResult:
        payload = {"merc_refund_ref_no": ref, "refundid": r["refundid"], "status": r["status"], "amount": str(r["amount"])}
        return RefundResult(ref, REFUND_SUCCESS, gateway_refund_id=r["refundid"], refund_date=r["date"], amount=r["amount"], raw_status="refunded",
                            sanitized=payload, raw_sha256=hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest())

    async def create_refund(self, request: RefundRequest) -> RefundResult:
        self._seen()
        mode = self.refund_mode
        if mode == "timeout_before_create":
            raise asyncio.TimeoutError()
        with self._lock:
            o = self._orders.get(request.merchant_order_ref)
            if o is None or o["status"] != STATUS_SUCCESS or o["txn"] != request.gateway_txn_ref:
                raise GatewayRejected("no such successful transaction")
            if money(request.refund_amount) != o["amount"] or money(request.txn_amount) != o["amount"]:
                raise GatewayRejected("only a full refund is accepted")
            if request.merc_refund_ref_no in self._refunds:
                raise GatewayRejected("duplicate refund reference")
            if mode == "fail":
                return RefundResult(request.merc_refund_ref_no, REFUND_FAILED, raw_status="rejected", sanitized={"status": "rejected"})
            r = {"refundid": "SIMREF" + secrets.token_hex(6), "status": "refunded", "amount": o["amount"], "date": datetime.now(timezone.utc)}
            self._refunds[request.merc_refund_ref_no] = r
        if mode == "timeout_after_create":                  # the gateway refunded, but SAP never hears about it
            raise asyncio.TimeoutError()
        return self._refund_result(request.merc_refund_ref_no, r)

    async def query_refund(self, merc_refund_ref_no: str) -> RefundResult:
        self._seen()
        if self.refund_query_down:
            raise ConnectionError("simulated refund-query outage")
        with self._lock:
            r = self._refunds.get(merc_refund_ref_no)
            r = dict(r) if r else None
        if r is None:
            return RefundResult(merc_refund_ref_no, REFUND_NOT_FOUND, raw_status="not found", sanitized={"status": "not found"})
        return self._refund_result(merc_refund_ref_no, r)
