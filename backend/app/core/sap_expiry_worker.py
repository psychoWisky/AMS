"""Standalone SAP payment-expiry and reconciliation worker.

Runs as its OWN OS process - never imported by `app.main` - mirroring `app.core.gradesheet_worker` and `app.core.email_worker`:

    python -m app.core.sap_expiry_worker

Each cycle (`SAP_EXPIRY_WORKER_POLL_INTERVAL`, validated 5..3600 s) resolves a bounded batch (`SAP_EXPIRY_WORKER_BATCH_SIZE`, 1..200) of
online payments that are still in flight past their `expires_at` (see `app.core.sap.expiry`), and every `SAP_RECONCILIATION_INTERVAL_SECONDS`
(60..86400 s) runs one reconciliation pass (`app.core.sap.reconciliation`; skipped, with a logged reason, when
`SAP_PAYMENT_RECONCILIATION_DAYS` is not configured). Expiry is ALSO enforced on the backend whenever such a payment is verified, called back,
confirmed or a new payment is started, so the worker is not the only enforcement point: it just makes abandoned attempts release the student's
open-payment slot and surfaces late successes without anyone opening a page. It is idempotent, row-locks one payment at a time, never touches
confirmed payments, never credits or refunds anything, and several instances (or the API at the same time) are safe. OPERATIONAL FALLBACK when
no worker runs: on-demand enforcement still applies, and an administrator can expire/cancel a stuck payment from the payments page.

STARTUP SAFETY: the worker refuses to start (exit code 2) when its configuration is unsafe - the same gateway/simulator rules as the API,
and a database whose environment marker disagrees with `ENVIRONMENT` (outside development/test a missing marker is also refused).
OBSERVABILITY: every cycle is recorded in `ams_sap_worker_heartbeat` (last run, last success, last error class, counters) which the admin
payments screen shows; the log carries one summary line per cycle that did anything. A cycle that raises is logged and counted and the loop
continues; SIGINT/SIGTERM (POSIX) or Ctrl+C finish the current cycle and stop cleanly, and a restart simply resumes (all state is in the database)."""
import asyncio
import logging
import signal
import sys
import time

from app.core.config import SIMULATOR_ENVIRONMENTS, settings
from app.core.sap import expiry, heartbeat, reconciliation
from app.core.sap.environment import verify_database_environment
from app.core.sap.gateways import assert_safe_gateway_configuration
from app.db.base import AsyncSessionLocal

logger = logging.getLogger("sap_expiry_worker")
_shutdown = asyncio.Event()
_last_reconciliation = [float("-inf")]   # monotonic time of the last attempted reconciliation pass (-inf = never in this process: the first cycle runs one)


def _request_shutdown() -> None:
    _shutdown.set()


def validate_configuration() -> None:
    """Pure settings checks (the field validators already bound every numeric value; this restates them for the worker's own start-up log
    and guards the combinations). Raises RuntimeError."""
    assert_safe_gateway_configuration()
    if not 5 <= settings.SAP_EXPIRY_WORKER_POLL_INTERVAL <= 3600 or not 1 <= settings.SAP_EXPIRY_WORKER_BATCH_SIZE <= 200:
        raise RuntimeError("Worker poll interval / batch size are outside their allowed ranges.")


async def startup_checks() -> None:
    """Refuse to run against a database whose environment marker disagrees with ENVIRONMENT (or, outside development/test, has none)."""
    validate_configuration()
    await verify_database_environment(require_marker=settings.ENVIRONMENT not in SIMULATOR_ENVIRONMENTS)


async def run_once() -> dict:
    async with AsyncSessionLocal() as db:
        return await expiry.sweep(db, settings.SAP_EXPIRY_WORKER_BATCH_SIZE)


async def run_reconciliation_if_due(force: bool = False) -> dict | None:
    """One reconciliation pass when its interval has elapsed. Never raises."""
    due = force or (time.monotonic() - _last_reconciliation[0]) >= settings.SAP_RECONCILIATION_INTERVAL_SECONDS
    if not due:
        return None
    _last_reconciliation[0] = time.monotonic()
    try:
        res = await reconciliation.run_reconciliation("worker")
    except reconciliation.ReconciliationNotConfigured:
        logger.warning("reconciliation skipped: SAP_PAYMENT_RECONCILIATION_DAYS is not configured")
        return {"status": "not_configured"}
    except Exception:  # noqa: BLE001
        logger.exception("reconciliation pass crashed; will retry next interval")
        return {"status": "crashed"}
    if res["status"] != "completed" or res["counts"].get("new") or res["counts"].get("resolved"):
        logger.info("sap reconciliation %s gateway=%s counts=%s", res["status"], res["gateway_health"], res["counts"])
    return res


def degradation(summary: dict) -> list[str]:
    """Why a cycle that did not raise was still not fully healthy: gateway failures during the expiry sweep (including a batch ended early by
    an outage), unexpected per-payment errors, or a reconciliation pass that found the gateway degraded / unavailable."""
    reasons = []
    for key in ("gateway_error", "aborted_gateway_outage", "error"):
        n = (summary.get("expiry") or {}).get(key)
        if n:
            reasons.append(f"expiry.{key}={n}")
    health = (summary.get("reconciliation") or {}).get("gateway_health")
    if health in ("degraded", "unavailable"):
        reasons.append(f"reconciliation.gateway={health}")
    return reasons


async def run_cycle() -> dict:
    """One worker cycle: expiry sweep, then reconciliation if due; the outcome is recorded in the heartbeat. Never raises."""
    summary: dict = {}
    failure: BaseException | None = None
    try:
        counts = await run_once()
        summary["expiry"] = counts
        if counts:
            logger.info("sap expiry sweep resolved %s", counts)
    except Exception as exc:  # noqa: BLE001
        failure = exc
        logger.exception("sap expiry sweep failed; will retry next cycle")
    rec = await run_reconciliation_if_due()
    if rec is not None:
        summary["reconciliation"] = {k: rec.get(k) for k in ("status", "gateway_health")}
        if rec.get("status") in ("failed", "crashed"):
            failure = failure or RuntimeError("reconciliation " + str(rec.get("status")))
    reasons = degradation(summary)
    summary["status"] = "error" if failure is not None else "degraded" if reasons else "ok"
    if reasons:
        summary["degraded_reasons"] = reasons
        logger.warning("sap worker cycle completed DEGRADED: %s", ", ".join(reasons))
    await heartbeat.beat(heartbeat.EXPIRY_WORKER, ok=failure is None, error=failure, counts=summary, poll_interval=settings.SAP_EXPIRY_WORKER_POLL_INTERVAL,
                         degraded=bool(reasons))
    return summary


async def run_forever() -> None:
    await startup_checks()
    logger.info("sap expiry worker started env=%s poll_interval=%ss batch=%s reconciliation_every=%ss lookback_days=%s", settings.ENVIRONMENT,
                settings.SAP_EXPIRY_WORKER_POLL_INTERVAL, settings.SAP_EXPIRY_WORKER_BATCH_SIZE, settings.SAP_RECONCILIATION_INTERVAL_SECONDS,
                settings.sap_reconciliation_days)
    await heartbeat.beat(heartbeat.EXPIRY_WORKER, started=True, poll_interval=settings.SAP_EXPIRY_WORKER_POLL_INTERVAL)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_shutdown)
        except NotImplementedError:
            pass  # Windows ProactorEventLoop: Ctrl+C still raises KeyboardInterrupt
    while not _shutdown.is_set():
        await run_cycle()
        try:
            await asyncio.wait_for(_shutdown.wait(), timeout=settings.SAP_EXPIRY_WORKER_POLL_INTERVAL)
        except asyncio.TimeoutError:
            pass
    logger.info("sap expiry worker stopped")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        asyncio.run(run_forever())
    except KeyboardInterrupt:
        logger.info("sap expiry worker stopped (KeyboardInterrupt)")
    except RuntimeError as exc:
        logger.error("sap expiry worker refuses to start: %s", exc)
        sys.exit(2)


if __name__ == "__main__":
    main()
