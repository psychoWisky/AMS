"""Bulk payment-expiry resolution (used by the expiry worker, by new-payment initiation and before an admission is closed).

For every online payment that is still in flight (`created`/`initiated`/`pending`) past its `expires_at`, the gateway is asked for the
AUTHORITATIVE status (outside any row lock, via `verification.verify_on_demand`, which then locks the single payment and applies the result):
  * CONCLUSIVELY closed   -> `expired` (releases the open-payment slot; history and events are kept) - only when the gateway states the order can no
                             longer be paid. An INCONCLUSIVE answer (pending, unknown, "cannot tell") never expires a payment: it stays in flight
                             and blocks a second payment until it reconciles, or until an administrator expires it WITH Finance & Accounts' confirmation;
  * success (LATE)        -> `needs_review` with the verification evidence preserved - never `gateway_verified`, never credited;
  * failed / cancelled    -> that status;
  * gateway unavailable   -> NOTHING changes (the payment stays in flight and is retried on a later sweep); the failed attempt is logged.
It never touches a confirmed, verified or already-closed payment (they are not selected, and the per-payment verification re-checks the
status under the row lock), is idempotent, and is safe to run concurrently with callbacks, confirmations and other workers.

ONE PROBLEM PAYMENT CANNOT STARVE THE REST: every payment is handled in its own try/except (any exception is counted, logged and the batch
goes on), candidates are ordered by the time of their last FAILED gateway attempt (never-failed first, so a payment that keeps failing
moves to the back of the queue instead of sitting at the head forever), and after `OUTAGE_ABORT_AFTER` consecutive gateway failures the
batch stops early - a gateway that is down is not hammered once per payment, and the next sweep simply tries again."""
import logging

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.sap import schedule, verification
from app.core.sap.common import now
from app.models.sap import FeeObligation, GatewayAttempt, Payment

logger = logging.getLogger("sap.expiry")
_IN_FLIGHT = ("created", "initiated", "pending")
OUTAGE_ABORT_AFTER = 3


def last_failed_attempt_at():
    """Correlated scalar: when the most recent NON-ok gateway attempt for the payment happened (NULL = never failed)."""
    return (select(func.max(GatewayAttempt.attempted_at))
            .where(GatewayAttempt.payment_id == Payment.id, GatewayAttempt.outcome.notin_(("ok", "unknown_status")))
            .correlate(Payment).scalar_subquery())


async def due_payment_ids(db: AsyncSession, limit: int, obligation_id=None, force: bool = False) -> list:
    """In-flight online payments past their deadline that are ELIGIBLE (not conclusively resolved) and DUE (age-based backoff, `schedule.py`) - not every
    historical payment. `force` ignores only the backoff (used right before an administrator closes an admission)."""
    q = select(Payment.id).where(Payment.status.in_(_IN_FLIGHT), Payment.expires_at.is_not(None), Payment.expires_at <= now(), *schedule.due_clause(force))
    if obligation_id is not None:
        q = q.where(Payment.obligation_id == obligation_id)
    return list((await db.execute(q.order_by(last_failed_attempt_at().asc().nulls_first(), Payment.expires_at).limit(limit))).scalars().all())


async def resolve_expired(db: AsyncSession, payment_id) -> str | None:
    """Resolve ONE stale payment. Returns the outcome label; 'gateway_error' when the gateway gave no usable answer (nothing changed);
    None when nothing was done (already resolved, simulator disallowed...)."""
    try:
        return await verification.verify_on_demand(db, payment_id, "reconciler", force=True)
    except verification.GatewayUnavailable as exc:
        await db.rollback()
        logger.warning("gateway unavailable while resolving payment %s (%s); it will be retried on a later sweep", payment_id, exc.kind)
        return "gateway_error"
    except HTTPException as exc:                      # simulator disallowed / gateway not configured: leave it for the next sweep
        await db.rollback()
        logger.warning("could not resolve payment %s: %s", payment_id, exc.detail)
        return None


async def sweep(db: AsyncSession, limit: int = 20) -> dict:
    """One bounded batch. Returns outcome counts; never raises for a single payment's failure."""
    counts: dict = {}
    ids = await due_payment_ids(db, limit)
    await db.rollback()                               # end the read transaction before the per-payment work
    consecutive = 0
    for pid in ids:
        try:
            outcome = await resolve_expired(db, pid) or "skipped"
        except Exception:                             # noqa: BLE001 - a poisoned payment must never end the batch
            await db.rollback()
            logger.exception("unexpected error resolving payment %s; continuing with the rest of the batch", pid)
            outcome = "error"
        counts[outcome] = counts.get(outcome, 0) + 1
        consecutive = consecutive + 1 if outcome == "gateway_error" else 0
        if consecutive >= OUTAGE_ABORT_AFTER:
            counts["aborted_gateway_outage"] = len(ids) - sum(v for k, v in counts.items() if k != "aborted_gateway_outage")
            logger.warning("gateway looks unavailable (%d consecutive failures); ending this batch early", consecutive)
            break
    return counts


async def resolve_expired_for_admission(_request_db: AsyncSession, admission_id) -> int:
    """Resolve stale in-flight payments of an admission's obligation (called before an administrator closes the admission).
    Runs in its OWN session so the caller's request session (and the objects loaded in it) is left untouched."""
    from app.db.base import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        ob = (await db.execute(select(FeeObligation.id).where(FeeObligation.admission_id == admission_id, FeeObligation.status.notin_(("cancelled", "refunded"))))).scalar_one_or_none()
        if ob is None:
            return 0
        ids = await due_payment_ids(db, 50, ob, force=True)
        await db.rollback()
        for pid in ids:
            await resolve_expired(db, pid)
        return len(ids)
