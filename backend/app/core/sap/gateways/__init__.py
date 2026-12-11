"""Gateway registry and the production safety checks.

`SAP_PAYMENT_GATEWAY` selects the gateway ("" = none: online payment unavailable, offline still works). `settings.ENVIRONMENT` is required and
already normalised/validated (see `app.core.config`). The simulator exists ONLY in the `development` and `test` environments;
`assert_safe_gateway_configuration()` refuses application startup otherwise, and the database refuses simulated payments unless its own
environment marker (`ams_sap_environment`, migration 0059) says development/test (see `app.core.sap.environment`)."""
from app.core.config import SIMULATOR_ENVIRONMENTS, settings
from app.core.sap.gateways.base import GatewayNotConfigured, PaymentGateway

_instances: dict[str, PaymentGateway] = {}


def _env() -> str:
    return (settings.ENVIRONMENT or "").strip().lower()


def configured_code() -> str:
    return (settings.SAP_PAYMENT_GATEWAY or "").strip().lower()


def simulator_allowed() -> bool:
    """True only in development/test AND when the simulator is explicitly the configured gateway. Re-evaluated on every call."""
    return _env() in SIMULATOR_ENVIRONMENTS and configured_code() == "simulator"


BILLDESK_RETRIEVAL_WINDOW_DAYS = 45      # BillDesk Retrieve Transaction: "review status of any transactions till 45 days" (the guide AVFU supplied)
BILLDESK_ORDER_VALIDITY_MINUTES = 30     # https://docs.billdesk.io/docs/neo-full-redirect: "Every order created with the Create Order API is valid for 30 minutes"
BILLDESK_EXPIRY_MARGIN_MINUTES = 5       # SAP's own deadline must not fall inside the gateway order's validity (a late payment would then be a review case)


def retrieval_window_days() -> int | None:
    """How many days back the configured gateway can retrieve a transaction (None = no known limit)."""
    return BILLDESK_RETRIEVAL_WINDOW_DAYS if configured_code() == "billdesk" else settings.SAP_GATEWAY_RETRIEVAL_WINDOW_DAYS


def effective_reconciliation_days() -> int | None:
    """The reconciliation lookback, never beyond what the gateway can retrieve."""
    days, window = settings.sap_reconciliation_days, retrieval_window_days()
    if days is None:
        return None
    return min(days, window) if window else days


def assert_safe_gateway_configuration() -> None:
    """Startup checks (raise RuntimeError to refuse to start):
      * the simulator is configured outside development/test (pilot, production, staging, testing…);
      * any online gateway is configured in a non-development environment without an explicit SAP_PAYMENT_EXPIRY_MINUTES or an explicit
        SAP_PAYMENT_RECONCILIATION_DAYS (neither period is fixed by AVFU, so neither may be guessed)."""
    code = configured_code()
    if code == "simulator" and _env() not in SIMULATOR_ENVIRONMENTS:
        raise RuntimeError(f"SAP_PAYMENT_GATEWAY=simulator is forbidden when ENVIRONMENT={_env()}. Refusing to start.")
    if code and _env() not in SIMULATOR_ENVIRONMENTS and settings.SAP_PAYMENT_EXPIRY_MINUTES is None:
        raise RuntimeError("An online payment gateway is configured but SAP_PAYMENT_EXPIRY_MINUTES is not set. Set it explicitly (5-10080) "
                           "or unset SAP_PAYMENT_GATEWAY to keep online payment disabled. Refusing to start.")
    if code == "billdesk":
        if (settings.SAP_PAYMENT_RECONCILIATION_DAYS or 0) > BILLDESK_RETRIEVAL_WINDOW_DAYS or (settings.SAP_GATEWAY_RETRIEVAL_WINDOW_DAYS or 0) > BILLDESK_RETRIEVAL_WINDOW_DAYS:
            raise RuntimeError(f"BillDesk can retrieve a transaction for at most {BILLDESK_RETRIEVAL_WINDOW_DAYS} days: SAP_PAYMENT_RECONCILIATION_DAYS "
                               f"(and SAP_GATEWAY_RETRIEVAL_WINDOW_DAYS) must not exceed it. Refusing to start.")
        minutes = settings.sap_payment_expiry_minutes
        if minutes is not None and minutes < BILLDESK_ORDER_VALIDITY_MINUTES + BILLDESK_EXPIRY_MARGIN_MINUTES:
            raise RuntimeError(f"A BillDesk order stays payable for {BILLDESK_ORDER_VALIDITY_MINUTES} minutes: SAP_PAYMENT_EXPIRY_MINUTES must be at least "
                               f"{BILLDESK_ORDER_VALIDITY_MINUTES + BILLDESK_EXPIRY_MARGIN_MINUTES}. Refusing to start.")
    if code and _env() not in SIMULATOR_ENVIRONMENTS and settings.SAP_PAYMENT_RECONCILIATION_DAYS is None:
        raise RuntimeError("An online payment gateway is configured but SAP_PAYMENT_RECONCILIATION_DAYS is not set. Set it explicitly (1-365) "
                           "or unset SAP_PAYMENT_GATEWAY to keep online payment disabled. Refusing to start.")
    if code == "billdesk":
        missing = [n for n in ("BILLDESK_MERCHANT_ID", "BILLDESK_CLIENT_ID", "BILLDESK_KEY_ID", "BILLDESK_ENCRYPTION_PASSWORD", "BILLDESK_SIGNING_PASSWORD")
                   if not (getattr(settings, n, "") or "").strip()]
        if missing:
            raise RuntimeError(f"SAP_PAYMENT_GATEWAY=billdesk but {', '.join(missing)} are not set. Refusing to start.")
        if len(settings.BILLDESK_ENCRYPTION_PASSWORD.encode("utf-8")) != 32:
            raise RuntimeError("BILLDESK_ENCRYPTION_PASSWORD must be exactly 32 bytes (AES-256-GCM). Refusing to start.")
        bd_env = (settings.BILLDESK_ENV or "").strip().lower()
        if bd_env not in ("uat", "prod"):
            raise RuntimeError("BILLDESK_ENV must be 'uat' or 'prod'. Refusing to start.")
        if (bd_env == "prod") != (_env() == "production"):            # production hosts only in production, and production never talks to UAT
            raise RuntimeError(f"BILLDESK_ENV={bd_env} does not match ENVIRONMENT={_env()} (production <-> prod only). Refusing to start.")


def get_gateway(code: str | None = None) -> PaymentGateway:
    code = (code or configured_code()).strip().lower()
    if not code or code != configured_code():
        raise GatewayNotConfigured("No such payment gateway is configured.")
    if code == "simulator" and not simulator_allowed():           # re-checked on EVERY call, never answered from the cache
        raise GatewayNotConfigured("The payment simulator is not available in this environment.")
    if code in _instances:
        return _instances[code]
    if code == "simulator":
        from app.core.sap.gateways.simulator import SimulatorGateway
        _instances[code] = SimulatorGateway()
    elif code == "billdesk":
        from app.core.sap.gateways.billdesk import BillDeskGateway
        _instances[code] = BillDeskGateway()
    else:
        raise GatewayNotConfigured("No such payment gateway is configured.")
    return _instances[code]
