"""Bulk payment-expiry resolution (used by the expiry worker, by new-payment initiation and before an admission is closed).

For every online payment that is still in flight (`created`/`initiated`/`pending`) past its `expires_at`, the gateway is asked for the
AUTHORITATIVE status (outside any row lock, via `verification.verify_on_demand`, which then locks the single payment and applies the result):
  * unresolved            -> `expired` (releases the open-payment slot; history and events are kept);
  * success (LATE)        -> `needs_review` with the verification evidence preserved — never `gateway_verified`, never credited;
  * failed / cancelled    -> that status.
It never touches a confirmed, verified or already-closed payment (they are not selected, and the per-payment verification re-checks the
status under the row lock), is idempotent, and is safe to run concurrently with callbacks, confirmations and other workers."""
import logging

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.sap import verification
from app.core.sap.common import now
from app.models.sap import FeeObligation, Payment

logger = logging.getLogger("sap.expiry")
_IN_FLIGHT = ("created", "initiated", "pending")


async def due_payment_ids(db: AsyncSession, limit: int, obligation_id=None) -> list:
    q = select(Payment.id).where(Payment.method == "online", Payment.status.in_(_IN_FLIGHT), Payment.expires_at.is_not(None), Payment.expires_at <= now())
    if obligation_id is not None:
        q = q.where(Payment.obligation_id == obligation_id)
    return list((await db.execute(q.order_by(Payment.expires_at).limit(limit))).scalars().all())


async def resolve_expired(db: AsyncSession, payment_id) -> str | None:
    """Resolve ONE stale payment. Returns the outcome label, or None when nothing was done (already resolved, gateway unavailable)."""
    try:
        return await verification.verify_on_demand(db, payment_id, "reconciler", force=True)
    except HTTPException as exc:                      # gateway unavailable / simulator disallowed: leave it for the next sweep
        await db.rollback()
        logger.warning("could not resolve payment %s: %s", payment_id, exc.detail)
        return None


async def sweep(db: AsyncSession, limit: int = 20) -> dict:
    """One bounded batch (oldest deadline first). Returns outcome counts."""
    counts: dict = {}
    ids = await due_payment_ids(db, limit)
    await db.rollback()                               # end the read transaction before the per-payment work
    for pid in ids:
        outcome = await resolve_expired(db, pid) or "skipped"
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


async def resolve_expired_for_admission(_request_db: AsyncSession, admission_id) -> int:
    """Resolve stale in-flight payments of an admission's obligation (called before an administrator closes the admission).
    Runs in its OWN session so the caller's request session (and the objects loaded in it) is left untouched."""
    from app.db.base import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        ob = (await db.execute(select(FeeObligation.id).where(FeeObligation.admission_id == admission_id, FeeObligation.status != "cancelled"))).scalar_one_or_none()
        if ob is None:
            return 0
        ids = await due_payment_ids(db, 50, ob)
        await db.rollback()
        for pid in ids:
            await resolve_expired(db, pid)
        return len(ids)
