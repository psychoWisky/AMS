"""The payment-gateway boundary. Admission, fee and payment logic only ever talk to `PaymentGateway`; nothing gateway-specific
(endpoints, signing, payload formats, status codes) may leak past it. Canonical statuses below are SAP's, not any gateway's."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Mapping, Optional

STATUS_SUCCESS = "success"
STATUS_FAILED = "failed"
STATUS_PENDING = "pending"
STATUS_CANCELLED = "cancelled"
STATUS_UNKNOWN = "unknown"
CANONICAL_STATUSES = (STATUS_SUCCESS, STATUS_FAILED, STATUS_PENDING, STATUS_CANCELLED, STATUS_UNKNOWN)

# Canonical REFUND outcomes. `failed` means the gateway DEFINITIVELY refused (no refund exists); `unknown` means SAP cannot tell (timeout, outage,
# unusable answer) and must NEVER be treated as a failure; `not_found` is only a QUERY answer: the gateway reports no such refund.
REFUND_SUCCESS = "succeeded"
REFUND_FAILED = "failed"
REFUND_UNKNOWN = "unknown"
REFUND_NOT_FOUND = "not_found"
CANONICAL_REFUND_STATUSES = (REFUND_SUCCESS, REFUND_FAILED, REFUND_UNKNOWN, REFUND_NOT_FOUND)


class GatewayError(Exception):
    """Base class for gateway-boundary failures. `kind` is the stable label stored in the attempt log; `transient` says whether a bounded
    retry of a READ-ONLY query is reasonable. Adapters raise these (or let OSError / asyncio.TimeoutError escape: `client` classifies them).
    Messages are never persisted (they could carry secrets); only `kind` and the class name are."""
    kind = "error"
    transient = False
    detail: Optional[str] = None      # a SANITISED, short diagnostic (e.g. "403 GNIAE0002"): HTTP status + validated gateway error identifiers only; goes to the attempt log, never to a student


class GatewayNotConfigured(GatewayError):
    """No usable gateway is configured (or the gateway is a non-operational stub)."""
    kind = "not_configured"


class GatewayTimeout(GatewayError):
    """The gateway did not answer within the configured timeout."""
    kind = "timeout"
    transient = True


class GatewayConnectionError(GatewayError):
    """The gateway could not be reached (DNS, TLS, refused, reset)."""
    kind = "connection"
    transient = True


class GatewayServiceError(GatewayError):
    """The gateway answered with a server-side failure / asked us to retry later (5xx, 'try again')."""
    kind = "service_error"
    transient = True


class GatewayRejected(GatewayError):
    """The gateway refused our request (authentication / configuration problem); retrying will not help."""
    kind = "rejected"


class GatewayProtocolError(GatewayError):
    """The response was malformed, inconsistent with the request, or the adapter failed unexpectedly."""
    kind = "malformed_response"


class InvalidCallback(GatewayError):
    """A callback failed authentication or could not be parsed. Never carries details that would help a forger."""


@dataclass(frozen=True)
class CheckoutRequest:
    merchant_order_ref: str
    amount: Decimal
    currency: str
    description: str
    return_url: str
    callback_url: str
    valid_until: Optional[datetime] = None        # SAP's own deadline for the attempt (a gateway may apply a shorter/longer validity of its own)
    client_ip: Optional[str] = None               # the student's browser (BillDesk Create Order `device`): from the request, never from the body
    user_agent: Optional[str] = None
    accept_header: Optional[str] = None


@dataclass(frozen=True)
class CheckoutInstruction:
    """How the browser is sent to the gateway. `kind` is gateway-defined (e.g. a redirect URL, an auto-posted form, a simulator page)."""
    kind: str
    url: Optional[str] = None
    fields: Mapping[str, str] = field(default_factory=dict)
    method: str = "GET"                           # how the browser reaches `url`: "GET" (redirect) or "POST" (an auto-submitted form carrying `fields`)
    gateway_order_ref: Optional[str] = None       # the gateway's own order id (BillDesk `bdorderid`), persisted on the payment
    valid_until: Optional[datetime] = None        # until when the gateway order can be paid, when the gateway says so


@dataclass(frozen=True)
class GatewayNotification:
    """An AUTHENTICATED callback, parsed into SAP's canonical form. It is a hint to go and verify, never proof of payment by itself."""
    merchant_order_ref: str
    gateway_txn_ref: Optional[str]
    status: str
    amount: Optional[Decimal]
    currency: Optional[str]
    raw_status: Optional[str] = None
    sanitized: Mapping = field(default_factory=dict)


@dataclass(frozen=True)
class GatewayStatus:
    """The AUTHORITATIVE answer of a server-to-server status query."""
    merchant_order_ref: str
    status: str
    gateway_txn_ref: Optional[str] = None
    amount: Optional[Decimal] = None
    currency: Optional[str] = None
    raw_status: Optional[str] = None
    sanitized: Mapping = field(default_factory=dict)
    raw_sha256: Optional[str] = None
    transaction_date: Optional[datetime] = None   # the gateway's own transaction date (a refund request needs it)
    order_closed: Optional[bool] = None           # True: the gateway states the order can no longer be paid; False: still payable; None: it cannot tell
    attempt_failed: bool = False                  # the LATEST attempt failed but the gateway can still accept another on the same order (so `status` is `pending`, not `failed`):
                                                  # SAP then closes the payment as failed only once its own deadline - which includes the gateway's order validity and a margin - has passed
    no_transaction: bool = False                  # the gateway has NO transaction for the order (nobody has paid or even attempted yet): `status` is `pending`; SAP leaves the payment
                                                  # alone until its own closing time and then expires it (the order can no longer take a payment by then)


@dataclass(frozen=True)
class RefundRequest:
    """A FULL refund of one gateway transaction. `merc_refund_ref_no` is SAP's unique, pre-generated reference for this refund (stored BEFORE the call)."""
    merc_refund_ref_no: str
    merchant_order_ref: str
    gateway_txn_ref: str
    gateway_txn_date: Optional[datetime]
    txn_amount: Decimal
    refund_amount: Decimal
    currency: str


@dataclass(frozen=True)
class RefundResult:
    merc_refund_ref_no: str
    status: str                                   # one of CANONICAL_REFUND_STATUSES
    gateway_refund_id: Optional[str] = None
    refund_date: Optional[datetime] = None
    amount: Optional[Decimal] = None
    raw_status: Optional[str] = None
    sanitized: Mapping = field(default_factory=dict)
    raw_sha256: Optional[str] = None


class PaymentGateway(ABC):
    code: str = ""
    is_simulated: bool = False

    def check_device(self, client_ip: Optional[str] = None, user_agent: Optional[str] = None, accept_header: Optional[str] = None) -> None:
        """Raise `GatewayRejected` when this gateway cannot accept the student's browser details. Called BEFORE a payment row exists, so an unsupported
        device creates no payment attempt. Pure (no I/O). The default accepts everything."""

    @abstractmethod
    async def create_checkout(self, request: CheckoutRequest) -> CheckoutInstruction: ...

    @abstractmethod
    def verify_callback(self, raw_body: bytes, headers: Mapping[str, str], query: Mapping[str, str]) -> GatewayNotification:
        """Authenticate cryptographically and parse; raise `InvalidCallback` on anything else."""

    @abstractmethod
    async def query_status(self, merchant_order_ref: str) -> GatewayStatus: ...

    @abstractmethod
    async def create_refund(self, request: RefundRequest) -> RefundResult:
        """Ask the gateway for a FULL refund. Called AT MOST ONCE per refund (the guarded client never retries it). Raise a `GatewayError`
        subclass for anything that is not a definitive answer; return `REFUND_FAILED` only when the gateway DEFINITIVELY refused."""

    @abstractmethod
    async def query_refund(self, merc_refund_ref_no: str) -> RefundResult:
        """The AUTHORITATIVE answer for a refund SAP asked for: `REFUND_SUCCESS`, `REFUND_FAILED` or `REFUND_NOT_FOUND`. Read-only (retry-safe)."""
