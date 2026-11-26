"""The payment-gateway boundary. Admission, fee and payment logic only ever talk to `PaymentGateway`; nothing gateway-specific
(endpoints, signing, payload formats, status codes) may leak past it. Canonical statuses below are SAP's, not any gateway's."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Mapping, Optional

STATUS_SUCCESS = "success"
STATUS_FAILED = "failed"
STATUS_PENDING = "pending"
STATUS_CANCELLED = "cancelled"
STATUS_UNKNOWN = "unknown"
CANONICAL_STATUSES = (STATUS_SUCCESS, STATUS_FAILED, STATUS_PENDING, STATUS_CANCELLED, STATUS_UNKNOWN)


class GatewayError(Exception):
    """Base class for gateway-boundary failures. `kind` is the stable label stored in the attempt log; `transient` says whether a bounded
    retry of a READ-ONLY query is reasonable. Adapters raise these (or let OSError / asyncio.TimeoutError escape: `client` classifies them).
    Messages are never persisted (they could carry secrets); only `kind` and the class name are."""
    kind = "error"
    transient = False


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


@dataclass(frozen=True)
class CheckoutInstruction:
    """How the browser is sent to the gateway. `kind` is gateway-defined (e.g. a redirect URL, an auto-posted form, a simulator page)."""
    kind: str
    url: Optional[str] = None
    fields: Mapping[str, str] = field(default_factory=dict)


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


class PaymentGateway(ABC):
    code: str = ""
    is_simulated: bool = False

    @abstractmethod
    async def create_checkout(self, request: CheckoutRequest) -> CheckoutInstruction: ...

    @abstractmethod
    def verify_callback(self, raw_body: bytes, headers: Mapping[str, str], query: Mapping[str, str]) -> GatewayNotification:
        """Authenticate cryptographically and parse; raise `InvalidCallback` on anything else."""

    @abstractmethod
    async def query_status(self, merchant_order_ref: str) -> GatewayStatus: ...

    # Refunds are a later, separately authorized workflow (migration 0059).
    async def initiate_refund(self, *args, **kwargs):  # pragma: no cover - deliberately unimplemented
        raise NotImplementedError("Refunds are not part of the initial SAP release.")
