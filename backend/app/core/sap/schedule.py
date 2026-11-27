"""WHICH payments the reconciliation / expiry sweep asks the gateway about, and WHEN.

Every authoritative gateway answer is passed through `update(payment, status)`, which records on the payment row what is now known
(`gateway_last_status`, `gateway_last_checked_at`) and decides two things:

  * `gateway_conclusive` - the transaction is conclusively resolved and is NEVER polled again. That is the case only when
      - the gateway reported SUCCESS (the payment then lives in `gateway_verified` / `confirmed` / review - the review process owns it), or
      - the gateway reported FAILED / CANCELLED / not-payable AND states the order is CLOSED (`order_closed is True`) AND the order's validity (or
        SAP's own deadline, whichever is later) ended more than `SAP_RECONCILIATION_SETTLE_MINUTES` ago. The settle period covers a payment that was
        in progress at the bank when the order closed, and the several attempts BillDesk allows on one order.
    An INCONCLUSIVE answer (pending, unknown, order state unknown, a gateway outage) is never conclusive: the payment stays eligible. A payment that an
    administrator expired manually (Finance-confirmed) while the gateway could not say is therefore tracked until the gateway settles it or the
    retrieval window ends.
  * `next_reconcile_at` - age-based BACKOFF so a long-unresolved payment is not hammered: every reconciliation interval for the first 2 hours after
    creation, every 30 minutes up to 24 hours, then every 6 hours. A payment never asked about (NULL) is due immediately.
Payments older than the gateway's retrieval window (BillDesk: 45 days) are no longer queried; reconciliation reports them
(`outside_retrieval_window`) for manual handling."""
from datetime import datetime, timedelta
from typing import Optional

from app.core.config import settings
from app.core.sap.common import now
from app.core.sap.gateways.base import STATUS_CANCELLED, STATUS_FAILED, STATUS_SUCCESS
from app.models.sap import Payment

_SETTLED_BY_SUCCESS = ("gateway_verified", "confirmed", "needs_review")


def backoff(created_at: datetime, at: Optional[datetime] = None) -> timedelta:
    age = (at or now()) - created_at
    if age <= timedelta(hours=2):
        return timedelta(seconds=settings.SAP_RECONCILIATION_INTERVAL_SECONDS)
    if age <= timedelta(hours=24):
        return timedelta(minutes=30)
    return timedelta(hours=6)


def closes_at(p: Payment) -> Optional[datetime]:
    """When the payment's gateway order can no longer be paid: the later of SAP's deadline and the gateway's own validity."""
    candidates = [d for d in (p.expires_at, p.gateway_valid_until) if d is not None]
    return max(candidates) if candidates else None


def update(p: Payment, st, at: Optional[datetime] = None) -> None:
    """Record an AUTHORITATIVE gateway answer on the (locked) payment and reschedule it. Never changes the payment's status."""
    at = at or now()
    if p.method != "online":
        return
    p.gateway_last_status = st.status
    p.gateway_last_checked_at = at
    if st.status == STATUS_SUCCESS or p.status in _SETTLED_BY_SUCCESS:
        p.gateway_conclusive, p.next_reconcile_at = True, None
        return
    closed_at = closes_at(p)
    settled = (st.status in (STATUS_FAILED, STATUS_CANCELLED) or p.status in ("expired", "failed", "cancelled")) and st.order_closed is True \
        and closed_at is not None and at >= closed_at + timedelta(minutes=settings.SAP_RECONCILIATION_SETTLE_MINUTES)
    if settled:
        p.gateway_conclusive, p.next_reconcile_at = True, None
        return
    p.gateway_conclusive = False
    p.next_reconcile_at = at + backoff(p.created_at, at)


def due_clause(force: bool = False):
    """SQL predicate: eligible (not conclusive) and due. `force` (an administrator-triggered pass) ignores the schedule but never the
    'conclusive' flag."""
    from sqlalchemy import or_
    base = (Payment.method == "online", Payment.gateway_conclusive.is_(False))
    if force:
        return base
    return (*base, or_(Payment.next_reconcile_at.is_(None), Payment.next_reconcile_at <= now()))
