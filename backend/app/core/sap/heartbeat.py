"""Worker last-run information (`ams_sap_worker_heartbeat`): the smallest thing that lets an operator (and the admin screen) tell a healthy
worker from a dead one. One row per worker name, upserted in its OWN short transaction; recording it never breaks the worker."""
import logging
from datetime import timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.sap.common import now
from app.models.sap import WorkerHeartbeat

logger = logging.getLogger("sap.heartbeat")
EXPIRY_WORKER = "sap_expiry_worker"


def _msg(error: Optional[BaseException]) -> Optional[str]:
    return None if error is None else type(error).__name__[:100]       # the class name only: exception messages can carry secrets


async def beat(worker: str, *, started: bool = False, ok: Optional[bool] = None, error: Optional[BaseException] = None,
               counts: Optional[dict] = None, poll_interval: Optional[int] = None, degraded: bool = False) -> None:
    """Record a start (`started=True`) or the end of one cycle (`ok=True|False`). A cycle that COMPLETED but ran under gateway trouble is
    `ok=True, degraded=True`: it is counted as a run, but it does NOT refresh `last_success_at` (that always means a fully healthy cycle) and
    it is not an error (no exception happened). The cycle's own status is in `counts["status"]` (ok / degraded / error). Never raises."""
    from app.db.base import AsyncSessionLocal
    t = now()
    vals: dict = {"environment": settings.ENVIRONMENT}
    if poll_interval is not None:
        vals["poll_interval_seconds"] = poll_interval
    if started:
        vals["started_at"] = t
    if ok is not None:
        vals["last_run_at"] = t
        if counts is not None:
            vals["last_counts"] = counts
        if ok:
            if not degraded:
                vals["last_success_at"] = t
        else:
            vals.update(last_error_at=t, last_error=_msg(error) or "error")
    try:
        async with AsyncSessionLocal() as db:
            stmt = pg_insert(WorkerHeartbeat).values(worker=worker, run_count=1 if ok is not None else 0, error_count=1 if ok is False else 0, **vals)
            upd = dict(vals)
            if ok is not None:
                upd["run_count"] = WorkerHeartbeat.run_count + 1
            if ok is False:
                upd["error_count"] = WorkerHeartbeat.error_count + 1
            await db.execute(stmt.on_conflict_do_update(index_elements=["worker"], set_=upd))
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("could not record worker heartbeat for %s", worker)


async def status(db: AsyncSession, worker: str = EXPIRY_WORKER) -> dict:
    """What the admin screen shows. `health`: 'running' (the last cycle was fully healthy), 'degraded' (the last cycle completed under gateway
    trouble or failed), 'stale' (no cycle for 3 poll intervals), 'never_run'. `cycle_status` is the last cycle's own status."""
    h = (await db.execute(select(WorkerHeartbeat).where(WorkerHeartbeat.worker == worker))).scalar_one_or_none()
    if h is None or h.last_run_at is None:
        return {"worker": worker, "health": "never_run", "cycle_status": None, "last_run_at": None, "last_success_at": None, "last_error_at": None, "last_error": None,
                "run_count": 0, "error_count": 0, "last_counts": None, "poll_interval_seconds": None, "started_at": h.started_at.isoformat() if h and h.started_at else None}
    interval = h.poll_interval_seconds or settings.SAP_EXPIRY_WORKER_POLL_INTERVAL
    stale = (now() - h.last_run_at) > timedelta(seconds=interval * 3 + 30)
    cycle = (h.last_counts or {}).get("status", "ok") if isinstance(h.last_counts, dict) else "ok"
    health = "stale" if stale else "degraded" if cycle in ("degraded", "error") else "running"
    return {"worker": worker, "health": health, "cycle_status": cycle, "last_run_at": h.last_run_at.isoformat(),
            "last_success_at": h.last_success_at.isoformat() if h.last_success_at else None,
            "last_error_at": h.last_error_at.isoformat() if h.last_error_at else None, "last_error": h.last_error,
            "run_count": h.run_count, "error_count": h.error_count, "last_counts": h.last_counts, "poll_interval_seconds": h.poll_interval_seconds,
            "started_at": h.started_at.isoformat() if h.started_at else None}
