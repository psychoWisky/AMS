"""BillDesk adapter: a NON-OPERATIONAL STUB.

AVFU has applied for a BillDesk merchant integration; the official documentation and credentials have not been received. Nothing
about BillDesk's endpoints, request signing/encryption, payload or callback formats, status-query API or API versions is assumed or
implemented here. Every operation fails closed. Implement this class from the official documentation only, with contract tests built
from its samples, and keep credentials in the environment / a secret store."""
from typing import Mapping

from app.core.sap.gateways.base import (
    CheckoutInstruction, CheckoutRequest, GatewayNotConfigured, GatewayNotification, GatewayStatus, PaymentGateway, RefundRequest, RefundResult,
)

_MSG = "The BillDesk integration is not implemented: it awaits AVFU's official merchant documentation and credentials."


class BillDeskGateway(PaymentGateway):
    code = "billdesk"
    is_simulated = False

    async def create_checkout(self, request: CheckoutRequest) -> CheckoutInstruction:
        raise GatewayNotConfigured(_MSG)

    def verify_callback(self, raw_body: bytes, headers: Mapping[str, str], query: Mapping[str, str]) -> GatewayNotification:
        raise GatewayNotConfigured(_MSG)

    async def query_status(self, merchant_order_ref: str) -> GatewayStatus:
        raise GatewayNotConfigured(_MSG)

    async def create_refund(self, request: RefundRequest) -> RefundResult:
        raise GatewayNotConfigured(_MSG)

    async def query_refund(self, merc_refund_ref_no: str) -> RefundResult:
        raise GatewayNotConfigured(_MSG)
