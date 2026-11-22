"""Standalone SAP payment-expiry sweeper.

Runs as its OWN OS process — never imported by `app.main` — mirroring `app.core.gradesheet_worker` and `app.core.email_worker`:

    python -m app.core.sap_expiry_worker

Each cycle resolves a bounded batch (`SAP_EXPIRY_WORKER_BATCH_SIZE`) of online payments that are still in flight past their `expires_at`
(see `app.core.sap.expiry`). Expiry is ALSO enforced on the backend whenever such a payment is verified, called back, confirmed or a new
payment is started, so the worker is not the only enforcement point: it just makes abandoned attempts release the student's open-payment slot
without anyone opening a page. It is idempotent, row-locks one payment at a time, never touches confirmed payments, and several instances
(or the API at the same time) are safe. OPERATIONAL FALLBACK when no worker runs: on-demand enforcement still applies, and an administrator
can expire/cancel a stuck payment from the payments page."""
import asyncio
import logging
import signal

from app.core.config import settings
from app.core.sap import expiry
from app.db.base import AsyncSessionLocal

logger = logging.getLogger("sap_expiry_worker")
_shutdown = asyncio.Event()


def _request_shutdown() -> None:
    _shutdown.set()


async def run_once() -> dict:
    async with AsyncSessionLocal() as db:
        return await expiry.sweep(db, settings.SAP_EXPIRY_WORKER_BATCH_SIZE)


async def run_forever() -> None:
    logger.info("sap expiry worker started poll_interval=%ss batch=%s", settings.SAP_EXPIRY_WORKER_POLL_INTERVAL, settings.SAP_EXPIRY_WORKER_BATCH_SIZE)
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_shutdown)
        except NotImplementedError:
            pass  # Windows ProactorEventLoop: Ctrl+C still raises KeyboardInterrupt
    while not _shutdown.is_set():
        try:
            counts = await run_once()
            if counts:
                logger.info("sap expiry sweep resolved %s", counts)
        except Exception:
            logger.exception("sap expiry sweep failed; will retry next cycle")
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


if __name__ == "__main__":
    main()
