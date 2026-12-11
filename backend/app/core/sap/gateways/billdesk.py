"""BillDesk adapter: Create Order + Retrieve Transaction over SYM JOSE, launched with the ACE SDK (docs.billdesk.io/docs/ace-sdk).

Sources (the pages BillDesk gave AVFU): the ACE SDK guide, Authentications and Endpoints, Retrieve Transaction and the Create
Order reference. Not guessed: where the guide is silent the adapter FAILS CLOSED (raises, or reports `unknown`), it never invents an answer.

  * `create_checkout`: POST /payments/ve1_2/orders/create. From the answer: `bdorderid` and the redirect link's `headers.authorization` (must start with
    "OToken ", passed on unchanged). The instruction (`kind="billdesk_ace"`) carries the environment's SDK script URL and {merchantId, bdOrderId,
    authToken, returnUrl}; `returnUrl` is our own `ru`. The token is a one-order, 30-minute credential for the student's own browser: it is never
    stored, logged or put in an exception. `rdata` is not used (the ACE guide does not list it).
  * `query_status`: POST /payments/ve1_2/transactions/get by mercid + orderid. auth_status 0300 success, 0002 pending, 0399 = the latest attempt failed:
    reported as `pending` with `attempt_failed` (BillDesk may accept another attempt on the same order; SAP closes the payment as failed only after its
    deadline, see `verification._apply_locked`); anything else is `unknown`. The browser return is never read as a status; there is no webhook, so
    `verify_callback` stays closed.
  * Refunds are NOT enabled (AVFU was provisioned for the payment SDK only): both refund calls fail closed.
Credentials live in the environment (`BILLDESK_*`); no key, token, `rdata` or response body is ever logged or put in an exception."""
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Mapping, Optional

import httpx

from app.core.config import settings
from app.core.sap.gateways import trace
from app.core.sap.gateways.base import (
    CheckoutInstruction, CheckoutRequest, GatewayConnectionError, GatewayNotConfigured, GatewayNotification, GatewayProtocolError, GatewayRejected,
    GatewayServiceError, GatewayStatus, PaymentGateway, RefundRequest, RefundResult, STATUS_PENDING, STATUS_SUCCESS, STATUS_UNKNOWN,
)
from app.core.sap.gateways.billdesk_jose import Jose, JoseError

# (API base, ACE SDK script URL). The script URLs are the ones in the ACE SDK guide (Step 2); the guide's Step 6 summary shows a UAT URL without
# "/merchant-uat" - an unexplained inconsistency in BillDesk's page, to be confirmed in UAT.
_ENVS = {
    "uat": ("https://uat1.billdesk.com/u2", "https://uat1.billdesk.com/merchant-uat/websdk/shared/billdesksdk.esm.js"),
    "prod": ("https://api.billdesk.com", "https://pay.billdesk.com/websdk/shared/billdesksdk.esm.js"),
}
_TOKEN_PREFIX = "OToken "
_TOKEN = re.compile(r"^OToken [\x21-\x7e]{1,2000}$")                # printable, no whitespace after the prefix
_AMOUNT = re.compile(r"^[1-9][0-9]{0,7}(\.[0-9]{1,2})?$")           # Create Order `amount` pattern
_IST = timezone(timedelta(hours=5, minutes=30))
_STATUS_MAP = {"0300": STATUS_SUCCESS, "0002": STATUS_PENDING, "0399": STATUS_PENDING}   # the only documented auth_status values; 0399 is pending + attempt_failed
_ATTEMPT_FAILED = "0399"
_NO_TRANSACTION = "TRNFE0001"                                      # Retrieve Transaction: 404 TRNFE0001 not_found_error = no transaction for this order (seen in UAT)
_ERR_ID = re.compile(r"^[A-Za-z0-9_]{1,32}$")                     # what may leave a BillDesk error body: short identifiers only
_SAFE_KEYS = ("objectid", "orderid", "mercid", "transactionid", "transaction_date", "amount", "currency", "auth_status", "transaction_error_code",
              "transaction_error_type", "transaction_error_desc", "payment_method_type", "txn_process_type")
_NO_REFUNDS = "BillDesk refunds are not enabled for this merchant."
_NO_WEBHOOK = "BillDesk is used without a webhook: status comes only from Retrieve Transaction."


def _device_ip(raw: Optional[str]) -> str:
    """BillDesk allows at most 15 characters. IPv4 (also an IPv4-mapped IPv6) fits; native IPv6 does not and is REFUSED rather than truncated
    (a truncated address is a false statement about the customer)."""
    try:
        ip = ip_address((raw or "").strip())
    except ValueError:
        raise GatewayRejected("device ip missing or invalid") from None
    if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if not isinstance(ip, IPv4Address):
        raise GatewayRejected("device ip is not IPv4")
    return str(ip)


def _device_parts(client_ip: Optional[str], user_agent: Optional[str], accept_header: Optional[str]) -> dict:
    ua = (user_agent or "").strip()[:255]
    accept = (accept_header or "").strip()[:255]
    if len(ua) < 10:
        raise GatewayRejected("device user agent missing")
    if len(accept) < 10:
        accept = "text/html,application/xhtml+xml"                  # documented 10..255 characters; the browser's own header is used whenever it is present
    return {"init_channel": "internet", "ip": _device_ip(client_ip), "user_agent": ua, "accept_header": accept}


def _device(request: CheckoutRequest) -> dict:
    return _device_parts(request.client_ip, request.user_agent, request.accept_header)


def _error_detail(status: int, body: bytes, jose: Jose) -> str:
    """HTTP status plus, when the (UNTRUSTED) error body is readable, its `error_code` / `error_type` - each only if it is a short plain identifier. The body is
    either plain JSON or a JOSE token (verified before it is read). Nothing else of it - no message, no field, no token - is ever kept."""
    detail = str(status)
    try:
        text = body[:65536].decode("utf-8").strip()
        obj = json.loads(text) if text.startswith("{") else (jose.unprotect(text) if text.count(".") == 2 else None)
    except (ValueError, JoseError):
        return detail
    if isinstance(obj, dict):
        ids = [v for v in (obj.get("error_code"), obj.get("error_type")) if isinstance(v, str) and _ERR_ID.match(v)]
        if ids:
            detail += " " + " ".join(ids)
    return detail


def _parse_dt(v) -> Optional[datetime]:
    if not isinstance(v, str):
        return None
    try:
        d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=_IST)


class BillDeskGateway(PaymentGateway):
    code = "billdesk"
    is_simulated = False

    def __init__(self, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self._transport = transport                                  # tests inject a mock transport; production never does
        self._ready_for: Optional[tuple] = None

    def _ready(self) -> None:
        """Builds the keys/hosts from the CURRENT settings on first use (so an unconfigured adapter fails closed with `GatewayNotConfigured`, as the stub did,
        instead of failing at construction). Re-reads the settings if they change."""
        cfg = (settings.BILLDESK_ENV, settings.BILLDESK_MERCHANT_ID, settings.BILLDESK_CLIENT_ID, settings.BILLDESK_KEY_ID,
               settings.BILLDESK_ENCRYPTION_PASSWORD, settings.BILLDESK_SIGNING_PASSWORD)
        if self._ready_for == cfg:
            return
        env = (settings.BILLDESK_ENV or "").strip().lower()
        if env not in _ENVS:
            raise GatewayNotConfigured("BILLDESK_ENV must be 'uat' or 'prod'.")
        mercid = (settings.BILLDESK_MERCHANT_ID or "").strip()
        if not mercid:
            raise GatewayNotConfigured("The BillDesk merchant id is not set.")
        try:
            jose = Jose(key_id=(settings.BILLDESK_KEY_ID or "").strip(), client_id=(settings.BILLDESK_CLIENT_ID or "").strip(),
                        enc_password=settings.BILLDESK_ENCRYPTION_PASSWORD or "", sign_password=settings.BILLDESK_SIGNING_PASSWORD or "")
        except JoseError:
            raise GatewayNotConfigured("The BillDesk credentials are incomplete or malformed.") from None
        self._base, self._sdk_url = _ENVS[env]
        self._mercid, self._jose, self._ready_for = mercid, jose, cfg

    # ── transport ────────────────────────────────────────────────────────────────────────────────────────────────────────────
    async def _post(self, path: str, body: dict) -> dict:
        """One JOSE request/response. Maps every failure onto the gateway taxonomy; never keeps or logs a body, token or key."""
        tid = trace.current() or trace.new_trace_id()
        headers = {"Content-Type": "application/jose", "Accept": "application/jose", "BD-Traceid": tid, "BD-Timestamp": datetime.now(_IST).strftime("%Y%m%d%H%M%S")}
        timeout = float(settings.SAP_GATEWAY_TIMEOUT_SECONDS)
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=timeout, follow_redirects=False) as http:
                resp = await http.post(self._base + path, content=self._jose.protect(body), headers=headers)
        except httpx.TimeoutException:
            raise TimeoutError() from None                           # classified as GatewayTimeout by the guarded client
        except httpx.TransportError:
            raise GatewayConnectionError("connection") from None
        if resp.status_code != 200:
            # 5xx: BillDesk's own failure (retry is reasonable for a read-only query). 4xx (authentication / validation / duplicate): retrying cannot help.
            # Either way only the sanitised status + error identifiers are kept (`detail`, attempt log); the message and the body are not.
            err = GatewayServiceError("service error") if resp.status_code >= 500 else GatewayRejected(f"http {resp.status_code}")
            err.detail = _error_detail(resp.status_code, resp.content, self._jose)
            raise err
        try:
            return self._jose.unprotect(resp.text)
        except JoseError:
            raise GatewayProtocolError("unreadable response") from None

    # ── checkout ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
    async def create_checkout(self, request: CheckoutRequest) -> CheckoutInstruction:
        self._ready()
        if request.currency != "INR":
            raise GatewayRejected("only INR is supported")
        amount = f"{request.amount:.2f}"
        if not _AMOUNT.match(amount) or Decimal(amount) != request.amount:      # never round: what BillDesk charges must equal what AMS asked for
            raise GatewayRejected("amount outside BillDesk's accepted format")
        body = {
            "mercid": self._mercid, "orderid": request.merchant_order_ref, "amount": amount,
            "order_date": datetime.now(_IST).strftime("%Y-%m-%dT%H:%M:%S+05:30"), "currency": "356", "ru": request.return_url,
            "itemcode": "DIRECT", "device": _device(request),
        }
        data = await self._post("/payments/ve1_2/orders/create", body)
        if data.get("orderid") != request.merchant_order_ref or data.get("mercid") != self._mercid or data.get("status") != "ACTIVE":
            raise GatewayProtocolError("order response does not match the request")
        try:
            same_amount = Decimal(str(data.get("amount"))) == request.amount
        except InvalidOperation:
            same_amount = False
        if not same_amount or data.get("currency") != "356":
            raise GatewayProtocolError("order response amount or currency does not match the request")
        bdorderid = data.get("bdorderid")
        link = next((l for l in (data.get("links") or []) if isinstance(l, dict) and l.get("rel") == "redirect"), None)
        if not isinstance(bdorderid, str) or not bdorderid or link is None:
            raise GatewayProtocolError("order response has no usable redirect link")
        params = link.get("parameters")
        if isinstance(params, dict) and params.get("bdorderid") not in (None, bdorderid):
            raise GatewayProtocolError("redirect link belongs to another order")
        headers = link.get("headers")
        token = headers.get("authorization") if isinstance(headers, dict) else None
        # The guide passes the value exactly as returned (it shows "OToken ..." as authToken): the prefix is required, never added or stripped.
        if not isinstance(token, str) or not token.startswith(_TOKEN_PREFIX) or not _TOKEN.match(token):
            raise GatewayProtocolError("order response has no usable authorization token")
        return CheckoutInstruction(
            kind="billdesk_ace", url=self._sdk_url,
            fields={"merchantId": self._mercid, "bdOrderId": bdorderid, "authToken": token, "returnUrl": request.return_url},
            gateway_order_ref=bdorderid, valid_until=_parse_dt(link.get("valid_date")))

    def check_device(self, client_ip: Optional[str] = None, user_agent: Optional[str] = None, accept_header: Optional[str] = None) -> None:
        _device_parts(client_ip, user_agent, accept_header)

    def verify_callback(self, raw_body: bytes, headers: Mapping[str, str], query: Mapping[str, str]) -> GatewayNotification:
        raise GatewayNotConfigured(_NO_WEBHOOK)

    # ── status ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
    async def query_status(self, merchant_order_ref: str) -> GatewayStatus:
        self._ready()
        try:
            data = await self._post("/payments/ve1_2/transactions/get", {"mercid": self._mercid, "orderid": merchant_order_ref})
        except GatewayRejected as e:
            # The order exists (we created it) but nobody has paid or even tried: BillDesk answers 404 TRNFE0001 rather than a status. That is "not paid yet", never a failure.
            detail = (getattr(e, "detail", None) or "").split()
            if detail[:1] == ["404"] and _NO_TRANSACTION in detail:
                return GatewayStatus(merchant_order_ref=merchant_order_ref, status=STATUS_PENDING, raw_status=_NO_TRANSACTION, no_transaction=True, order_closed=None)
            raise
        if data.get("orderid") != merchant_order_ref or data.get("mercid") != self._mercid:
            raise GatewayProtocolError("status response does not match the request")
        raw = data.get("auth_status")
        status = _STATUS_MAP.get(raw if isinstance(raw, str) else "", STATUS_UNKNOWN)
        amount = None
        if isinstance(data.get("amount"), str):                      # `amount`, never `charge_amount` (which includes the surcharge)
            try:
                amount = Decimal(data["amount"])
            except InvalidOperation:
                raise GatewayProtocolError("bad amount") from None
        cur = data.get("currency")
        currency = "INR" if cur == "356" else (cur if isinstance(cur, str) and len(cur) == 3 else None)
        txn = data.get("transactionid")
        tdate = _parse_dt(data.get("transaction_date"))
        return GatewayStatus(
            merchant_order_ref=merchant_order_ref, status=status, gateway_txn_ref=txn if isinstance(txn, str) and txn else None, amount=amount, currency=currency,
            raw_status=raw if isinstance(raw, str) else None, sanitized={k: data[k] for k in _SAFE_KEYS if isinstance(data.get(k), str)},
            attempt_failed=raw == _ATTEMPT_FAILED,
            raw_sha256=hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest(), transaction_date=tdate,
            order_closed=None)          # BillDesk's guide does not say when an order is closed: never claimed here (see docs/SAP_PHASE4_OPERATIONS.md)

    async def create_refund(self, request: RefundRequest) -> RefundResult:
        raise GatewayNotConfigured(_NO_REFUNDS)

    async def query_refund(self, merc_refund_ref_no: str) -> RefundResult:
        raise GatewayNotConfigured(_NO_REFUNDS)
