"""Gateway-independent payment RECONCILIATION.

What it does (and, as importantly, what it never does):
  * It RE-CHECKS closed online payments (`expired`/`failed`/`cancelled`, created within `SAP_PAYMENT_RECONCILIATION_DAYS`) with the gateway
    through the ordinary verification path. A success found there moves the payment to `needs_review` with its evidence and a structured
    reason (exactly what a late callback does) - it is a REVIEW CASE, never a credit.
  * It computes de-duplicated FINDINGS (`ams_sap_reconciliation_findings`): at most one open finding per (payment, kind), refreshed - not
    repeated - by every run, and resolved automatically when the condition is gone.
  * It NEVER credits, confirms, refunds, reverses, cancels or otherwise settles a payment, never touches an obligation or an admission, and
    never decides a business rule. Findings are for administrators; resolution is always an explicit administrator action.
  * It is idempotent and safe to repeat or to run twice at once (a partial unique index allows one `running` pass; a crashed pass is
    marked `abandoned` after `STALE_RUN_MINUTES`).
  * It records every pass (`ams_sap_reconciliation_runs`: when, source, lookback, counts, gateway health) so a GATEWAY OUTAGE is visible as
    such (`gateway_health` = degraded / unavailable, `verification_error` findings) and is never confused with a genuinely failed payment.
The lookback is configuration (`SAP_PAYMENT_RECONCILIATION_DAYS`); there is no silent production default: when it is unset outside
development/test the run refuses (`ReconciliationNotConfigured`). Gateway re-checks are bounded (`SAP_RECONCILIATION_BATCH_SIZE`)."""
import logging
from datetime import timedelta
from typing import Optional

from sqlalchemy import and_, exists, func, literal_column, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.sap import refunds, schedule, verification
from app.core.sap.common import now
from app.core.sap.gateways import effective_reconciliation_days, retrieval_window_days
from app.core.sap.sap_audit import audit
from app.models.sap import (
    DUPLICATE_REVIEW_REASONS, FeeObligation, GatewayAttempt, Payment, PaymentEvent, PaymentStatusHistory, ReconciliationFinding, ReconciliationRun,
    Refund, SemesterAdmission,
)

logger = logging.getLogger("sap.reconciliation")
STALE_RUN_MINUTES = 30
RECHECK_AFTER = timedelta(hours=1)                  # the worker does not re-ask about a payment it asked about this recently (an administrator run ignores it)
UNPROCESSED_CALLBACK_AFTER = timedelta(minutes=5)
OUTAGE_ABORT_AFTER = 3
_CLOSED = ("expired", "failed", "cancelled")
_LATE = ("late_success_after_expiry", "late_success_after_close")
_MISMATCH = ("amount_mismatch", "currency_mismatch", "transaction_reference_mismatch", "transaction_reference_conflict", "gateway_contradiction")


class ReconciliationNotConfigured(RuntimeError):
    """SAP_PAYMENT_RECONCILIATION_DAYS is not set (and this is not development/test): reconciliation will not guess a period."""


def _latest_attempt(col):
    return (select(col).where(GatewayAttempt.payment_id == Payment.id, GatewayAttempt.kind == "status_query")
            .order_by(GatewayAttempt.attempted_at.desc()).limit(1).correlate(Payment).scalar_subquery())


async def _open_run(db, days: int, source: str) -> Optional[ReconciliationRun]:
    await db.execute(update(ReconciliationRun).where(ReconciliationRun.status == "running", ReconciliationRun.started_at < now() - timedelta(minutes=STALE_RUN_MINUTES))
                     .values(status="abandoned", finished_at=now(), error="stale: the pass did not finish"))
    run = ReconciliationRun(lookback_days=days, source=source, status="running")
    db.add(run)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return None
    return run


async def _repoll(db, days: int, force: bool) -> dict:
    """Ask the gateway again about ELIGIBLE UNRESOLVED closed online payments only: not conclusively resolved (`schedule.py`), DUE by their age-based
    backoff (an administrator-triggered pass ignores the backoff, never the 'conclusive' flag), inside the lookback AND the gateway's retrieval window
    (BillDesk: 45 days), and not already adjudicated by an administrator. Bounded, longest-waiting first, outage-aware."""
    window = retrieval_window_days()
    cutoff = now() - timedelta(days=min(days, window) if window else days)
    # A payment that has ALREADY been through administrator review (it has a `needs_review` step in its history) is not asked about again:
    # the administrator has adjudicated it, and re-polling would only pull it back into review on every pass.
    reviewed = exists().where(PaymentStatusHistory.payment_id == Payment.id, PaymentStatusHistory.to_status == "needs_review")
    q = select(Payment.id).where(*schedule.due_clause(force), Payment.status.in_(_CLOSED), Payment.created_at >= cutoff, ~reviewed)
    ids = list((await db.execute(q.order_by(Payment.next_reconcile_at.asc().nulls_first(), Payment.created_at).limit(settings.SAP_RECONCILIATION_BATCH_SIZE))).scalars().all())
    await db.rollback()
    out: dict = {"polled": 0, "gateway_errors": 0, "outcomes": {}}
    consecutive = 0
    for pid in ids:
        try:
            outcome = await verification.verify_on_demand(db, pid, "reconciler", force=True, states=_CLOSED)
            out["polled"] += 1
            consecutive = 0
        except verification.GatewayUnavailable:
            await db.rollback()
            out["polled"] += 1
            out["gateway_errors"] += 1
            consecutive += 1
            outcome = "gateway_error"
        except Exception:                                     # noqa: BLE001 - one problem payment never ends the pass
            await db.rollback()
            logger.exception("reconciliation could not re-check payment %s", pid)
            out["polled"] += 1
            outcome, consecutive = "error", 0
        out["outcomes"][outcome or "skipped"] = out["outcomes"].get(outcome or "skipped", 0) + 1
        if consecutive >= OUTAGE_ABORT_AFTER:
            out["aborted_gateway_outage"] = True
            break
    return out


async def _detect(db, days: int) -> dict:
    """Read-only: the findings that exist right now, as {(payment_id, kind): detail}."""
    cutoff = now() - timedelta(days=days)
    found: dict = {}
    refunded = {r[0] for r in (await db.execute(select(Refund.payment_id).where(Refund.status == "succeeded"))).all()}     # money already returned: review is over
    for pid, reason, ob_status, created, student in (await db.execute(
            select(Payment.id, Payment.review_reason, FeeObligation.status, Payment.created_at, Payment.student_id)
            .join(FeeObligation, FeeObligation.id == Payment.obligation_id).where(Payment.status == "needs_review"))).all():
        if pid in refunded:
            continue
        d = {"review_reason": reason, "since": created.isoformat()}
        found[(pid, "manual_review")] = d
        if reason in _LATE:
            found[(pid, "late_success")] = d
        if reason in DUPLICATE_REVIEW_REASONS or ob_status == "paid":
            found[(pid, "duplicate_payment")] = d
        if reason in _MISMATCH:
            found[(pid, "amount_or_reference_mismatch")] = d
    for pid, verified in (await db.execute(select(Payment.id, Payment.verified_at).where(Payment.status == "gateway_verified"))).all():
        found[(pid, "verified_unconfirmed")] = {"verified_at": verified.isoformat() if verified else None}
    for pid, adm_status in (await db.execute(
            select(Payment.id, SemesterAdmission.status).join(FeeObligation, FeeObligation.id == Payment.obligation_id)
            .join(SemesterAdmission, SemesterAdmission.id == FeeObligation.admission_id)
            .where(Payment.status == "confirmed", SemesterAdmission.status.in_(("awaiting_confirmation", "needs_review"))))).all():
        found[(pid, "confirmed_not_admitted")] = {"admission_status": adm_status}
    ok_after_expiry = exists().where(GatewayAttempt.payment_id == Payment.id, GatewayAttempt.kind == "status_query",
                                     GatewayAttempt.outcome.in_(("ok", "unknown_status")), GatewayAttempt.attempted_at >= Payment.expires_at)
    for (pid,) in (await db.execute(select(Payment.id).where(Payment.method == "online", Payment.status == "expired", Payment.created_at >= cutoff, ~ok_after_expiry))).all():
        found[(pid, "gateway_unresolved")] = {"note": "expired without a successful answer from the gateway"}
    for pid, outcome, at in (await db.execute(
            select(Payment.id, _latest_attempt(GatewayAttempt.outcome), _latest_attempt(GatewayAttempt.attempted_at))
            .where(Payment.method == "online", Payment.status.in_(("created", "initiated", "pending") + ("expired",)), Payment.created_at >= cutoff))).all():
        if outcome not in (None, "ok"):
            found[(pid, "verification_error")] = {"last_outcome": outcome, "at": at.isoformat() if at else None}
    window = retrieval_window_days()
    if window:                                                 # beyond the gateway's retrieval window nothing can be asked: report it for manual handling
        old = now() - timedelta(days=window)
        for (pid,) in (await db.execute(select(Payment.id).where(
                *schedule.due_clause(True), Payment.status.in_(("created", "initiated", "pending", "expired", "failed", "cancelled")), Payment.created_at < old))).all():
            found[(pid, "outside_retrieval_window")] = {"window_days": window, "note": "older than the gateway can retrieve; resolve manually with the gateway provider"}
    manual = exists().where(PaymentStatusHistory.payment_id == Payment.id, PaymentStatusHistory.actor_type == "admin", PaymentStatusHistory.to_status == "expired",
                            PaymentStatusHistory.finance_request_id.is_not(None))
    for (pid,) in (await db.execute(select(Payment.id).where(*schedule.due_clause(True), Payment.status == "expired", manual))).all():
        found[(pid, "manually_expired_unresolved")] = {"note": "expired by an administrator with Finance confirmation while the gateway could not settle it; still tracked"}
    for rid, pid, rstatus in (await db.execute(select(Refund.id, Refund.payment_id, Refund.status).where(Refund.status.in_(("submitting", "unknown"))))).all():
        found[(pid, "refund_unresolved")] = {"refund_id": str(rid), "refund_status": rstatus}
    for pid, n, first in (await db.execute(
            select(PaymentEvent.payment_id, func.count(), func.min(PaymentEvent.received_at))
            .where(PaymentEvent.source == "callback", PaymentEvent.outcome.is_(None), PaymentEvent.payment_id.is_not(None),
                   PaymentEvent.received_at >= cutoff, PaymentEvent.received_at < now() - UNPROCESSED_CALLBACK_AFTER).group_by(PaymentEvent.payment_id))).all():
        found[(pid, "unprocessed_callback")] = {"events": n, "oldest": first.isoformat()}
    return found


async def _sync_findings(db, found: dict) -> dict:
    t = now()
    new = refreshed = 0
    for (pid, kind), detail in found.items():
        stmt = pg_insert(ReconciliationFinding).values(payment_id=pid, kind=kind, detail=detail, first_seen_at=t, last_seen_at=t)
        stmt = stmt.on_conflict_do_update(index_elements=["payment_id", "kind"], index_where=ReconciliationFinding.resolved_at.is_(None),
                                          set_={"last_seen_at": t, "detail": detail}).returning(literal_column("(xmax = 0)"))
        if (await db.execute(stmt)).scalar_one():
            new += 1
        else:
            refreshed += 1
    resolved = 0
    for fid, pid, kind in (await db.execute(select(ReconciliationFinding.id, ReconciliationFinding.payment_id, ReconciliationFinding.kind)
                                            .where(ReconciliationFinding.resolved_at.is_(None)))).all():
        if (pid, kind) not in found:
            await db.execute(update(ReconciliationFinding).where(ReconciliationFinding.id == fid, ReconciliationFinding.resolved_at.is_(None)).values(resolved_at=t))
            resolved += 1
    return {"new": new, "refreshed": refreshed, "resolved": resolved, "open": len(found)}


def _health(poll: dict) -> str:
    if not poll["polled"]:
        return "not_checked"
    if poll["gateway_errors"] == 0:
        return "ok"
    return "unavailable" if poll["gateway_errors"] >= poll["polled"] else "degraded"


async def run_reconciliation(source: str = "worker", *, actor_id=None, recheck_after: Optional[timedelta] = None) -> dict:
    """One pass. Returns {"status": "completed"|"already_running"|"failed", "run_id", "gateway_health", "counts"}.
    Raises `ReconciliationNotConfigured` when no lookback is configured. The pass itself never raises for a gateway problem."""
    from app.db.base import AsyncSessionLocal
    days = effective_reconciliation_days()                         # the configured lookback, never beyond what the gateway can retrieve
    if days is None:
        raise ReconciliationNotConfigured("SAP_PAYMENT_RECONCILIATION_DAYS is not set; reconciliation does not guess a period.")
    async with AsyncSessionLocal() as db:
        run = await _open_run(db, days, source)
        if run is None:
            return {"status": "already_running", "run_id": None, "gateway_health": None, "counts": {}}
        run_id = run.id
        try:
            force = recheck_after is not None and recheck_after.total_seconds() == 0          # an administrator-triggered pass ignores the backoff schedule
            poll = await _repoll(db, days, force)
            rp = await refunds.reconcile_due(db, settings.SAP_RECONCILIATION_BATCH_SIZE, force=force)            # Retrieve Refund for submitting / unknown refunds
            poll["polled"] += rp["polled"]
            poll["gateway_errors"] += rp["gateway_errors"]
            found = await _detect(db, days)
            sync = await _sync_findings(db, found)
            counts = {"lookback_days": days, "polled": poll["polled"], "gateway_errors": poll["gateway_errors"], "poll_outcomes": poll["outcomes"],
                      "aborted_gateway_outage": bool(poll.get("aborted_gateway_outage")), "refunds": rp, **sync}
            health = _health(poll)
            await db.execute(update(ReconciliationRun).where(ReconciliationRun.id == run_id).values(status="completed", finished_at=now(), counts=counts, gateway_health=health))
            audit(db, actor_id, "reconciliation.run", "reconciliation", run_id, new={"counts": counts, "gateway_health": health, "source": source},
                  actor_kind="SYSTEM" if actor_id is None else None)
            await db.commit()
            return {"status": "completed", "run_id": str(run_id), "gateway_health": health, "counts": counts}
        except Exception as exc:                              # noqa: BLE001
            await db.rollback()
            logger.exception("reconciliation pass failed")
            await db.execute(update(ReconciliationRun).where(ReconciliationRun.id == run_id).values(status="failed", finished_at=now(), error=type(exc).__name__[:100]))
            await db.commit()
            return {"status": "failed", "run_id": str(run_id), "gateway_health": None, "counts": {}}
