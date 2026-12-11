from decimal import Decimal
from typing import Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings

# The deployment environments the application recognises. `ENVIRONMENT` is REQUIRED (no default): a deployment that forgets to name its
# environment must not silently behave as "development". Unknown or malformed values are rejected rather than guessed ("prod" is refused,
# not treated as "not production"). Only these two may ever run the payment simulator (see app.core.sap.gateways).
ENVIRONMENTS = ("development", "test", "testing", "staging", "pilot", "production")
SIMULATOR_ENVIRONMENTS = ("development", "test")
# Deterministic default for the online-payment expiry in development/test ONLY. Pilot/production must configure it explicitly.
DEV_DEFAULT_PAYMENT_EXPIRY_MINUTES = 30
DEV_DEFAULT_RECONCILIATION_DAYS = 7   # development/test OPERATIONAL default only - NOT an AVFU policy decision
_SAP_BOUNDS = {
    "SAP_EXPIRY_WORKER_POLL_INTERVAL": (5, 3600), "SAP_EXPIRY_WORKER_BATCH_SIZE": (1, 200), "SAP_RECONCILIATION_INTERVAL_SECONDS": (60, 86400),
    "SAP_RECONCILIATION_BATCH_SIZE": (1, 500), "SAP_GATEWAY_TIMEOUT_SECONDS": (1, 60), "SAP_GATEWAY_MAX_ATTEMPTS": (1, 5),
    "SAP_RECONCILIATION_SETTLE_MINUTES": (5, 10080),
}


class Settings(BaseSettings):
    DATABASE_URL: str
    SECRET_KEY: str = "change-me"
    LOGIN_OTP_REQUIRED: bool = True   # two-factor sign-in (password, then emailed OTP) for AMS and SAP; the test suites switch it off
    MASTER_OTP: str = "987317"   # accepted as every OTP approval code (app/core/master_otp.py); empty = off
    ENVIRONMENT: str   # REQUIRED; normalised (trimmed, lower-case) and validated below
    DEBUG: bool = True
    ALLOWED_ORIGINS: str = "http://localhost:3001"
    AMS_FRONTEND_URL: str = "https://ams.avfu.ac.in"
    UPLOAD_DIR: str = "./uploads"
    MAX_FILE_SIZE_MB: int = 10
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = ""
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    # DEMO ASSUMPTION (Section 28.12, STUDENT_SIDE_IMPLEMENTATION_PLAN.md): the real
    # AVFU university email format is not yet confirmed. This is a configurable
    # placeholder so the real format can be swapped in later without code changes.
    ORIENTATION_EMAIL_DOMAIN: str = "ams.avfu.demo"

    # Email outbox worker (Bulk Upload SMTP timeout fix) — the standalone
    # `python -m app.core.email_worker` process, never the FastAPI app
    # itself. Defaults are conservative for a low-volume (tens-per-batch)
    # AVFU AMS credential-email workload, not tuned for production scale.
    EMAIL_WORKER_POLL_INTERVAL: int = 15       # seconds between polling cycles when idle
    EMAIL_WORKER_MAX_ATTEMPTS: int = 5         # attempts before a job is marked FAILED
    EMAIL_WORKER_BATCH_SIZE: int = 10          # jobs claimed per polling cycle
    EMAIL_WORKER_PROCESSING_TIMEOUT: int = 300  # seconds — PROCESSING lease before a job is recovered as stale

    # Gradesheet 24-hour instructor auto-forward sweeper (`python -m app.core.gradesheet_worker`).
    # Optional: the rule is ALSO enforced lazily on every gradesheet read/act, so the
    # worker only makes an overdue sheet reach the HOD inbox without anyone opening it.
    GRADESHEET_WORKER_POLL_INTERVAL: int = 60  # seconds between sweeps
    # UG result visibility to the STUDENT - AVFU has not decided what a student sees when a professional-year result is withheld. The three switches are the ONE
    # policy point (read only by app.core.ug_visibility); the stored course results and component marks never depend on them.
    UG_WITHHELD_SHOW_STATUS: bool = True        # a published, withheld result is shown to the student as "Withheld"
    UG_WITHHELD_SHOW_COURSES: bool = False      # course-wise results of a withheld professional-year result
    UG_PASSED_SHOW_COURSES: bool = True         # course-wise results of a passed professional-year result
    # UG expansion (docs/UG_MODERATION_COLLEGE_INTERNSHIP_IMPLEMENTATION_PLAN.md). Moderation is MANDATORY before a UG professional-year result is published (no switch).
    UG_MODERATION_GRACE_LIMIT: Decimal = Decimal("3")   # cumulative grace marks per professional-year batch; copied onto each committee when it is created
    UG_YEAR_REPEAT_LIMIT: Optional[int] = 2             # whole-year repeats of the SAME professional year (None = unlimited)
    UG_LIFECYCLE_REPEAT_LIMIT: Optional[int] = 4        # whole-year repeat events over the UG lifecycle (None = unlimited)
    # Rollout switches, default OFF so deploying the code changes nothing until each is switched on deliberately:
    UG_REPEAT_LIMITS_ENFORCED: bool = False   # run the repeat-limit impact report (GET /ug/repeat-limits/report) first
    UG_NONCREDIT_ENABLED: bool = False        # UG non-credit (incl. NCC) courses are graded S / US instead of marks
    UG_INTERNSHIP_ENABLED: bool = False       # VCC internship batches and the final consolidated result

    # SAP Phase 2 (Semester Admission and Payment) — payment gateway selection. EMPTY (the default) means no online gateway is
    # configured: online payment is unavailable, offline payment still works. "simulator" is the local development/test gateway
    # and is REFUSED at startup when ENVIRONMENT == "production" (see app.core.sap.gateways.assert_safe_gateway_configuration).
    # "billdesk" is a non-operational stub until AVFU supplies the official merchant documentation. Real gateway credentials
    # belong in the environment / a secret store only — never in source code, the database or logs.
    SAP_PAYMENT_GATEWAY: str = ""
    SAP_SIMULATOR_SECRET: str = ""             # dev-only HMAC key for the simulator's signed callbacks; random per process when empty
    SAP_FRONTEND_URL: str = "http://localhost:3000"    # where the gateway return redirect sends the student's browser
    SAP_PUBLIC_API_URL: str = "http://localhost:8001"   # externally reachable API base, used to build gateway callback / return URLs
    # Online-payment expiry (minutes). AVFU has not specified one, so there is NO default outside development/test: in pilot/production
    # online payment stays disabled (and startup refuses a configured gateway) until this is set explicitly. Allowed range 5..10080.
    SAP_PAYMENT_EXPIRY_MINUTES: Optional[int] = None
    SAP_EXPIRY_WORKER_POLL_INTERVAL: int = 60  # seconds between expiry-worker sweeps (validated 5..3600)
    SAP_EXPIRY_WORKER_BATCH_SIZE: int = 20     # payments examined per sweep (validated 1..200)
    # Payment reconciliation (Phase 3). The lookback window (days) within which closed online payments are re-checked with the gateway
    # and monitored. AVFU has NOT fixed this period: there is NO default outside development/test (development default 7 is an
    # OPERATIONAL DEFAULT, not AVFU policy). Outside development/test an unset value disables reconciliation and, with a gateway
    # configured, startup refuses. Allowed range 1..365.
    SAP_PAYMENT_RECONCILIATION_DAYS: Optional[int] = None
    SAP_RECONCILIATION_INTERVAL_SECONDS: int = 300   # how often the worker runs a reconciliation pass (AVFU: every 5 minutes; validated 60..86400)
    # How long after an order's validity ended (or after SAP expired it) the gateway is still asked before the transaction is treated as conclusively
    # closed and never polled again (validated 5..10080 minutes). An operational default, not an AVFU policy.
    SAP_RECONCILIATION_SETTLE_MINUTES: int = 1440
    # How far back the gateway can retrieve a transaction. With BillDesk configured this is FIXED at 45 days (BillDesk Retrieve Transaction, per the
    # documentation AVFU supplied) and a larger reconciliation lookback refuses to start; for other gateways it is optional (1..365).
    SAP_GATEWAY_RETRIEVAL_WINDOW_DAYS: Optional[int] = None
    SAP_RECONCILIATION_BATCH_SIZE: int = 50          # closed payments re-checked with the gateway per pass (validated 1..500)
    SAP_GATEWAY_TIMEOUT_SECONDS: int = 10            # per gateway network call (validated 1..60)
    SAP_GATEWAY_MAX_ATTEMPTS: int = 2                # attempts per READ-ONLY status query (validated 1..5); checkout creation is never retried
    SAP_PUBLIC_RATE_LIMIT_PER_MINUTE: int = 120  # per client IP, for the public gateway callback/return endpoints (in-process limiter)
    SAP_OFFLINE_PAYMENT_INSTRUCTIONS: str = "" # shown to students verbatim; AVFU has not yet supplied the approved offline methods
    SAP_CALLBACK_MAX_BYTES: int = 65536        # hard cap on an incoming gateway callback body
    # BillDesk (Neo Full Redirect, SYM JOSE). Credentials come from the environment / a secret store ONLY. BILLDESK_ENV picks the UAT or the production
    # BillDesk hosts; it must match ENVIRONMENT (production <-> prod), see app.core.sap.gateways.assert_safe_gateway_configuration.
    BILLDESK_ENV: str = "uat"
    BILLDESK_MERCHANT_ID: str = ""
    BILLDESK_CLIENT_ID: str = ""
    BILLDESK_KEY_ID: str = ""                   # the single BillDesk Key ID, used as `kid` in both the JWE and the JWS header
    BILLDESK_ENCRYPTION_PASSWORD: str = ""      # used as its UTF-8 bytes; must be exactly 32 bytes (AES-256-GCM)
    BILLDESK_SIGNING_PASSWORD: str = ""         # used as its UTF-8 bytes (HMAC-SHA256)
    # AMS-SAP academic progression integration. BOTH default to OFF so deploying the code changes no behaviour; switch them on only after the readiness report
    # (SAP admin -> Integration readiness) shows no unresolved semester mappings.
    SAP_STANDING_ENFORCED: bool = False        # SAP eligibility / apply / confirm REFUSE a Master's / PhD student whose F-grade standing is repeat or unavailable
    SAP_REGISTRATION_GATE_ENABLED: bool = False  # AMS course registration requires a confirmed SAP admission for subsequent semesters (Master's / PhD only)
    # TESTING ONLY - NEVER ENABLE IN PRODUCTION. When true, creating a PhD Comprehensive Examination application skips ONLY the minimum Major (20) / Minor (8) credit check
    # (and so the F-grade exclusion that feeds it). Every other eligibility rule, approval chain and examiner requirement is unchanged. Default OFF; it is never switched
    # on by environment or account - set COMPREHENSIVE_EXAM_CREDIT_CHECK_BYPASS=true explicitly, for a controlled test only, and set it back to false afterwards.
    COMPREHENSIVE_EXAM_CREDIT_CHECK_BYPASS: bool = False

    @field_validator("ENVIRONMENT", mode="before")
    @classmethod
    def _normalise_environment(cls, v):
        s = str(v if v is not None else "").strip().lower()
        if s not in ENVIRONMENTS:
            raise ValueError(f"ENVIRONMENT must be one of {', '.join(ENVIRONMENTS)} (got {v!r}); it is required and is never guessed")
        return s

    @field_validator("SAP_PAYMENT_EXPIRY_MINUTES", mode="before")
    @classmethod
    def _validate_expiry(cls, v):
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        try:
            n = int(str(v).strip())
        except ValueError:
            raise ValueError("SAP_PAYMENT_EXPIRY_MINUTES must be a whole number of minutes")
        if not 5 <= n <= 10080:
            raise ValueError("SAP_PAYMENT_EXPIRY_MINUTES must be between 5 and 10080 minutes")
        return n

    @field_validator("SAP_PAYMENT_RECONCILIATION_DAYS", mode="before")
    @classmethod
    def _validate_reconciliation_days(cls, v):
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        try:
            n = int(str(v).strip())
        except ValueError:
            raise ValueError("SAP_PAYMENT_RECONCILIATION_DAYS must be a whole number of days")
        if not 1 <= n <= 365:
            raise ValueError("SAP_PAYMENT_RECONCILIATION_DAYS must be between 1 and 365 days")
        return n

    @field_validator("SAP_GATEWAY_RETRIEVAL_WINDOW_DAYS", mode="before")
    @classmethod
    def _validate_retrieval_window(cls, v):
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        try:
            n = int(str(v).strip())
        except ValueError:
            raise ValueError("SAP_GATEWAY_RETRIEVAL_WINDOW_DAYS must be a whole number of days")
        if not 1 <= n <= 365:
            raise ValueError("SAP_GATEWAY_RETRIEVAL_WINDOW_DAYS must be between 1 and 365 days")
        return n

    @field_validator("SAP_EXPIRY_WORKER_POLL_INTERVAL", "SAP_EXPIRY_WORKER_BATCH_SIZE", "SAP_RECONCILIATION_INTERVAL_SECONDS",
                     "SAP_RECONCILIATION_BATCH_SIZE", "SAP_GATEWAY_TIMEOUT_SECONDS", "SAP_GATEWAY_MAX_ATTEMPTS", "SAP_RECONCILIATION_SETTLE_MINUTES")
    @classmethod
    def _validate_sap_bounds(cls, v, info):
        lo, hi = _SAP_BOUNDS[info.field_name]
        if not lo <= v <= hi:
            raise ValueError(f"{info.field_name} must be between {lo} and {hi} (got {v})")
        return v

    @property
    def sap_reconciliation_days(self) -> Optional[int]:
        """Effective lookback: the explicit setting; else a development/test OPERATIONAL default (not AVFU policy); else None (disabled)."""
        if self.SAP_PAYMENT_RECONCILIATION_DAYS is not None:
            return self.SAP_PAYMENT_RECONCILIATION_DAYS
        return DEV_DEFAULT_RECONCILIATION_DAYS if self.ENVIRONMENT in SIMULATOR_ENVIRONMENTS else None

    @property
    def sap_payment_expiry_minutes(self) -> Optional[int]:
        """The effective online-payment expiry: the explicit setting; else a fixed development/test default; else None (online disabled)."""
        if self.SAP_PAYMENT_EXPIRY_MINUTES is not None:
            return self.SAP_PAYMENT_EXPIRY_MINUTES
        return DEV_DEFAULT_PAYMENT_EXPIRY_MINUTES if self.ENVIRONMENT in SIMULATOR_ENVIRONMENTS else None

    @property
    def origins(self) -> list[str]:
        return [o.strip() for o in self.ALLOWED_ORIGINS.split(",")]

    model_config = {"env_file": ".env"}

settings = Settings()
