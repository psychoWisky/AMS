"""SAP Phase 4: gateway metadata, reconciliation scheduling, attempt trace ids, new finding kinds

Revision ID: 0062_sap_gateway_reconciliation
Revises: 0061_sap_finance_role
Create Date: 2026-11-27

Additive. No financial record is changed.

`ams_sap_payments` gains
  gateway_order_ref (the gateway's order id), gateway_valid_until (until when that order can be paid), gateway_txn_date (the gateway's own
  transaction date - a refund request needs it), gateway_last_status / gateway_last_checked_at / gateway_conclusive / next_reconcile_at (what
  the reconciliation knows about the transaction, so only ELIGIBLE UNRESOLVED payments are polled and a conclusively resolved one never is).
  `gateway_order_ref` and `gateway_txn_date` are recorded once and then immutable (trigger).
`ams_sap_gateway_attempts` gains `trace_id` (the unique request id sent to the gateway) and accepts the refund kinds `refund_create` / `refund_query`.
`ams_sap_reconciliation_findings` accepts the kinds `outside_retrieval_window`, `manually_expired_unresolved`, `refund_unresolved`.

Downgrade: refused while any payment carries gateway metadata, any attempt carries a trace id / refund kind, or any finding has a new kind,
unless the project's explicit override SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 is set (as for 0053-0057 and 0060); nothing is deleted without it.
"""
import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0062_sap_gateway_reconciliation"
down_revision: Union[str, None] = "0061_sap_finance_role"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OLD_KIND = "kind IN ('status_query','checkout')"
_NEW_KIND = "kind IN ('status_query','checkout','refund_create','refund_query')"
_OLD_FINDINGS = ("kind IN ('gateway_unresolved','verification_error','unprocessed_callback','late_success','amount_or_reference_mismatch',"
                 "'duplicate_payment','manual_review','verified_unconfirmed','confirmed_not_admitted')")
_NEW_FINDINGS = ("kind IN ('gateway_unresolved','verification_error','unprocessed_callback','late_success','amount_or_reference_mismatch',"
                 "'duplicate_payment','manual_review','verified_unconfirmed','confirmed_not_admitted','outside_retrieval_window',"
                 "'manually_expired_unresolved','refund_unresolved')")
_NEW_FINDING_LIST = "'outside_retrieval_window','manually_expired_unresolved','refund_unresolved'"

_META_GUARD = """CREATE OR REPLACE FUNCTION sap_payment_gateway_meta_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.gateway_order_ref IS NOT NULL AND NEW.gateway_order_ref IS DISTINCT FROM OLD.gateway_order_ref THEN
    RAISE EXCEPTION 'SAP integrity: the gateway order reference is recorded once' USING ERRCODE = '23000';
  END IF;
  IF OLD.gateway_txn_date IS NOT NULL AND NEW.gateway_txn_date IS DISTINCT FROM OLD.gateway_txn_date THEN
    RAISE EXCEPTION 'SAP integrity: the gateway transaction date is recorded once' USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END $$"""


def _ts(name):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def upgrade() -> None:
    conn = op.get_bind()
    op.add_column("ams_sap_payments", sa.Column("gateway_order_ref", sa.String(64)))
    op.add_column("ams_sap_payments", _ts("gateway_valid_until"))
    op.add_column("ams_sap_payments", _ts("gateway_txn_date"))
    op.add_column("ams_sap_payments", sa.Column("gateway_last_status", sa.String(20)))
    op.add_column("ams_sap_payments", _ts("gateway_last_checked_at"))
    op.add_column("ams_sap_payments", sa.Column("gateway_conclusive", sa.Boolean, nullable=False, server_default=sa.false()))
    op.add_column("ams_sap_payments", _ts("next_reconcile_at"))
    conn.exec_driver_sql("CREATE INDEX ix_sap_payment_reconcile_due ON ams_sap_payments (next_reconcile_at) WHERE method = 'online' AND NOT gateway_conclusive")
    conn.exec_driver_sql(_META_GUARD)
    conn.exec_driver_sql("CREATE TRIGGER trg_ams_sap_payments_gateway_meta BEFORE UPDATE OF gateway_order_ref, gateway_txn_date ON ams_sap_payments "
                         "FOR EACH ROW EXECUTE FUNCTION sap_payment_gateway_meta_guard()")

    op.add_column("ams_sap_gateway_attempts", sa.Column("trace_id", sa.String(40)))
    op.drop_constraint("ck_sap_attempt_kind", "ams_sap_gateway_attempts", type_="check")
    op.create_check_constraint("ck_sap_attempt_kind", "ams_sap_gateway_attempts", _NEW_KIND)

    op.drop_constraint("ck_sap_finding_kind", "ams_sap_reconciliation_findings", type_="check")
    op.create_check_constraint("ck_sap_finding_kind", "ams_sap_reconciliation_findings", _NEW_FINDINGS)


_PROTECTED = (
    ("ams_sap_payments (gateway metadata)", "SELECT count(*) FROM ams_sap_payments WHERE gateway_order_ref IS NOT NULL OR gateway_txn_date IS NOT NULL OR gateway_valid_until IS NOT NULL",
     "payment(s) with recorded gateway metadata"),
    ("ams_sap_gateway_attempts", "SELECT count(*) FROM ams_sap_gateway_attempts WHERE trace_id IS NOT NULL OR kind IN ('refund_create','refund_query')",
     "gateway attempt(s) with a trace id or a refund kind"),
    ("ams_sap_reconciliation_findings", f"SELECT count(*) FROM ams_sap_reconciliation_findings WHERE kind IN ({_NEW_FINDING_LIST})", "reconciliation finding(s) of a Phase 4 kind"),
)


def downgrade() -> None:
    conn = op.get_bind()
    override = os.environ.get("SAP_ALLOW_DESTRUCTIVE_DOWNGRADE") == "1"
    if not override:
        for name, sql, what in _PROTECTED:
            n = conn.exec_driver_sql(sql).scalar()
            if n:
                raise RuntimeError(f"Refusing to downgrade: {name} holds {n} {what} (SAP Phase 4 data). "
                                   "Set SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 only with explicit authorization.")
    else:                                                        # explicit authorization: rows the old constraints cannot hold are removed
        conn.exec_driver_sql("SELECT set_config('sap.allow_purge', 'on', true)")
        conn.exec_driver_sql("DELETE FROM ams_sap_gateway_attempts WHERE kind IN ('refund_create','refund_query')")
        conn.exec_driver_sql(f"DELETE FROM ams_sap_reconciliation_findings WHERE kind IN ({_NEW_FINDING_LIST})")
    op.drop_constraint("ck_sap_finding_kind", "ams_sap_reconciliation_findings", type_="check")
    op.create_check_constraint("ck_sap_finding_kind", "ams_sap_reconciliation_findings", _OLD_FINDINGS)
    op.drop_constraint("ck_sap_attempt_kind", "ams_sap_gateway_attempts", type_="check")
    op.create_check_constraint("ck_sap_attempt_kind", "ams_sap_gateway_attempts", _OLD_KIND)
    op.drop_column("ams_sap_gateway_attempts", "trace_id")
    conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_ams_sap_payments_gateway_meta ON ams_sap_payments")
    conn.exec_driver_sql("DROP FUNCTION IF EXISTS sap_payment_gateway_meta_guard()")
    conn.exec_driver_sql("DROP INDEX IF EXISTS ix_sap_payment_reconcile_due")
    for c in ("next_reconcile_at", "gateway_conclusive", "gateway_last_checked_at", "gateway_last_status", "gateway_txn_date", "gateway_valid_until", "gateway_order_ref"):
        op.drop_column("ams_sap_payments", c)
