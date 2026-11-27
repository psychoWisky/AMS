"""SAP Phase 4 corrections: Finance confirmation for CANCELLING an unresolved online payment, a payment-ROW guard, and the refund-after-review rule.

AVFU decisions implemented here (database side):
  * A SAP Administrator cancels an unresolved online payment only after Finance & Accounts confirmed it (`cancellation_confirmation`, a new Finance
    request kind with the same binding / single-use rules as `expiry_confirmation`; at most ONE open payment request of either kind per payment).
  * `sap_payment_close_guard` (BEFORE UPDATE OF status ON ams_sap_payments): an in-flight ONLINE payment may become `expired` / `cancelled` only
      - with a Finance confirmation of the matching kind that was CONSUMED IN THIS VERY TRANSACTION for THIS payment and exactly this action
        (`consumed_ref = 'payment:<id>:<new status>'`, `consumed_at = transaction_timestamp()`), is approved, and is not stale (its bound verification /
        event counts still match) - so an approval cannot be reused later, for another payment, or for the other action; or
      - by a non-administrator path the application declares for the transaction (`sap.close_basis` = `student` [cancel only] or `system`: the student's
        own cancellation, the gateway's / reconciler's conclusion, system clean-up). The basis is a transaction-local setting exactly like `sap.allow_purge`:
        it protects against code and SQL that does not know the rule, not against a deliberate spoof by someone who can already run arbitrary SQL as the
        application's database role.
    The existing history guard now also covers an administrator's CANCELLATION.
  * A payment under manual review is NEVER refundable (`sap_refund_payment_problem` no longer has a `needs_review` branch): only a confirmed payment of a
    rejected admission can be refunded, after SAP Admin recorded eligibility.
Downgrade: refuses while any cancellation confirmation exists (the recorded history depends on it); otherwise restores the 0063 / 0064 functions."""
import importlib.util
from pathlib import Path
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0065_sap_payment_close_guard"
down_revision: Union[str, None] = "0064_sap_finance_requests"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _mod(name: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_M63 = _mod("0063_sap_refunds")
_M64 = _mod("0064_sap_finance_requests")

_NEEDS_REVIEW = """  ELSIF p.status = 'needs_review' THEN
    IF NOT EXISTS (SELECT 1 FROM ams_sap_gateway_verifications WHERE payment_id = p.id AND outcome = 'accepted') THEN
      RETURN 'a payment held in review can be refunded only when the gateway verified its success';
    END IF;
    RETURN NULL;
"""
_PAYMENT_PROBLEM = _M63._PAYMENT_PROBLEM.replace(_NEEDS_REVIEW, "").replace(
    "'only a confirmed payment, or a payment held in review, can be refunded'",
    "'only a confirmed payment can be refunded: a payment under review must first reach a recorded outcome'")
assert _PAYMENT_PROBLEM != _M63._PAYMENT_PROBLEM and "needs_review" not in _PAYMENT_PROBLEM

_FINREQ_GUARD = _M64._FINREQ_GUARD.replace("an expiry confirmation concerns an unresolved online payment", "an expiry or cancellation confirmation concerns an unresolved online payment")
assert _FINREQ_GUARD != _M64._FINREQ_GUARD

_HISTORY_GUARD = """CREATE OR REPLACE FUNCTION sap_history_expiry_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE need text;
BEGIN
  IF NEW.actor_type = 'admin' AND NEW.to_status IN ('expired', 'cancelled') AND NEW.from_status IN ('created', 'initiated', 'pending')
     AND EXISTS (SELECT 1 FROM ams_sap_payments p WHERE p.id = NEW.payment_id AND p.method = 'online') THEN
    need := CASE NEW.to_status WHEN 'expired' THEN 'expiry_confirmation' ELSE 'cancellation_confirmation' END;
    IF NEW.finance_request_id IS NULL OR NOT EXISTS (
         SELECT 1 FROM ams_sap_finance_requests fr WHERE fr.id = NEW.finance_request_id AND fr.kind = need
            AND fr.payment_id = NEW.payment_id AND fr.status = 'consumed' AND fr.decision = 'approved') THEN
      RAISE EXCEPTION 'SAP integrity: an administrator expires or cancels an unresolved online payment only with a Finance & Accounts confirmation consumed for that payment' USING ERRCODE = '23000';
    END IF;
  END IF;
  RETURN NEW;
END $$"""

_CLOSE_GUARD = """CREATE OR REPLACE FUNCTION sap_payment_close_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE basis text; need text; fr record; v int; e int;
BEGIN
  IF NEW.status IN ('expired', 'cancelled') AND OLD.status IN ('created', 'initiated', 'pending') AND OLD.method = 'online' THEN
    basis := coalesce(current_setting('sap.close_basis', true), '');
    IF basis = 'system' OR (basis = 'student' AND NEW.status = 'cancelled') THEN
      RETURN NEW;
    END IF;
    need := CASE NEW.status WHEN 'expired' THEN 'expiry_confirmation' ELSE 'cancellation_confirmation' END;
    SELECT * INTO fr FROM ams_sap_finance_requests f
      WHERE f.payment_id = OLD.id AND f.kind = need AND f.status = 'consumed' AND f.decision = 'approved'
        AND f.consumed_ref = 'payment:' || OLD.id::text || ':' || NEW.status AND f.consumed_at = transaction_timestamp();
    IF fr.id IS NULL THEN
      RAISE EXCEPTION 'SAP integrity: an unresolved online payment is % by an administrator only with a Finance & Accounts % consumed for this payment in this transaction', NEW.status, need
        USING ERRCODE = '23000';
    END IF;
    SELECT count(*) INTO v FROM ams_sap_gateway_verifications WHERE payment_id = OLD.id;
    SELECT count(*) INTO e FROM ams_sap_payment_events WHERE payment_id = OLD.id;
    IF (fr.bound ->> 'verifications')::int IS DISTINCT FROM v OR (fr.bound ->> 'events')::int IS DISTINCT FROM e THEN
      RAISE EXCEPTION 'SAP integrity: the Finance & Accounts confirmation is stale: the payment changed after it was approved' USING ERRCODE = '23000';
    END IF;
  END IF;
  RETURN NEW;
END $$"""

_KINDS = "kind IN ('reopen_clearance','expiry_confirmation','cancellation_confirmation')"
_OLD_KINDS = "kind IN ('reopen_clearance','expiry_confirmation')"


def upgrade() -> None:
    conn = op.get_bind()
    op.drop_constraint("ck_sap_finreq_kind", "ams_sap_finance_requests", type_="check")
    op.create_check_constraint("ck_sap_finreq_kind", "ams_sap_finance_requests", _KINDS)
    conn.exec_driver_sql("DROP INDEX uq_sap_finreq_open_expiry")
    conn.exec_driver_sql("CREATE UNIQUE INDEX uq_sap_finreq_open_payment ON ams_sap_finance_requests (payment_id) "
                         "WHERE kind IN ('expiry_confirmation','cancellation_confirmation') AND status IN ('pending','approved')")
    conn.exec_driver_sql(_FINREQ_GUARD)
    conn.exec_driver_sql(_HISTORY_GUARD)
    conn.exec_driver_sql(_PAYMENT_PROBLEM)
    conn.exec_driver_sql(_CLOSE_GUARD)
    conn.exec_driver_sql("CREATE TRIGGER trg_ams_sap_payments_close BEFORE UPDATE OF status ON ams_sap_payments FOR EACH ROW EXECUTE FUNCTION sap_payment_close_guard()")


def downgrade() -> None:
    conn = op.get_bind()
    n = conn.exec_driver_sql("SELECT count(*) FROM ams_sap_finance_requests WHERE kind = 'cancellation_confirmation'").scalar()
    if n:
        raise RuntimeError(f"Refusing to downgrade: ams_sap_finance_requests holds {n} cancellation confirmation(s) that authorise recorded payment cancellations. "
                           "They cannot be removed without rewriting history.")
    conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_ams_sap_payments_close ON ams_sap_payments")
    conn.exec_driver_sql("DROP FUNCTION IF EXISTS sap_payment_close_guard()")
    conn.exec_driver_sql(_M63._PAYMENT_PROBLEM)
    conn.exec_driver_sql(_M64._HISTORY_GUARD)
    conn.exec_driver_sql(_M64._FINREQ_GUARD)
    conn.exec_driver_sql("DROP INDEX uq_sap_finreq_open_payment")
    conn.exec_driver_sql("CREATE UNIQUE INDEX uq_sap_finreq_open_expiry ON ams_sap_finance_requests (payment_id) WHERE kind = 'expiry_confirmation' AND status IN ('pending','approved')")
    op.drop_constraint("ck_sap_finreq_kind", "ams_sap_finance_requests", type_="check")
    op.create_check_constraint("ck_sap_finreq_kind", "ams_sap_finance_requests", _OLD_KINDS)
