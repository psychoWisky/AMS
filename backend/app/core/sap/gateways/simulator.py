"""Local-only SIMULATED payment gateway for development and automated tests.

Never available in production (see `gateways.simulator_allowed`). Its callbacks are signed with a dev-only HMAC key so the REAL
verification path (signature check + authoritative status query) is exercised. State lives in this process only. Simulated
transactions are always flagged (`is_simulated`, `SIM-` references) and the database refuses them when `sap.environment` is
'production'. It can simulate success, failure, pending, cancellation, duplicate / delayed / out-of-order callbacks, bad
signatures, amount mismatches and missing callbacks (set the outcome but never deliver)."""
import hashlib
import hmac
import json
import secrets
import threading
from datetime import datetime, timezone
from decimal import Decimal
from typing import Mapping, Optional

from app.core.config import settings
from app.core.sap.gateways.base import (
    CheckoutInstruction, CheckoutRequest, GatewayStatus, GatewayNotification, InvalidCallback, PaymentGateway,
    STATUS_CANCELLED, STATUS_FAILED, STATUS_PENDING, STATUS_SUCCESS, STATUS_UNKNOWN,
)
from app.core.sap.money import money

SIGNATURE_HEADER = "x-sim-signature"
OUTCOMES = (STATUS_SUCCESS, STATUS_FAILED, STATUS_PENDING, STATUS_CANCELLED)


class SimulatorGateway(PaymentGateway):
    code = "simulator"
    is_simulated = True

    def __init__(self) -> None:
        self._orders: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._secret = (settings.SAP_SIMULATOR_SECRET or secrets.token_hex(16)).encode()

    # ── test / dev controls ────────────────────────────────────────────────────────────────────────────────────────
    def reset(self) -> None:
        with self._lock:
            self._orders.clear()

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
            if amount is not None:
                o["amount"] = money(amount)
            if currency is not None:
                o["currency"] = currency
            return dict(o)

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
        with self._lock:
            self._orders[request.merchant_order_ref] = {
                "status": STATUS_PENDING, "amount": money(request.amount), "currency": request.currency,
                "txn": "SIMTXN" + secrets.token_hex(8),
            }
        return CheckoutInstruction(kind="simulator", url=None, fields={"merchant_order_ref": request.merchant_order_ref})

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
        with self._lock:
            o = self._orders.get(merchant_order_ref)
            o = dict(o) if o else None
        if o is None:
            return GatewayStatus(merchant_order_ref, STATUS_UNKNOWN, raw_status="no such order")
        payload = {"order": merchant_order_ref, "status": o["status"], "amount": str(o["amount"]), "currency": o["currency"], "txn": o["txn"]}
        return GatewayStatus(
            merchant_order_ref, o["status"], gateway_txn_ref=o["txn"], amount=o["amount"], currency=o["currency"], raw_status=o["status"],
            sanitized=payload, raw_sha256=hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest(),
        )
