"""SAP Phase 3: gateway attempts, payment reconciliation, structured review reasons, worker heartbeat, rejected-admission reopening

Revision ID: 0060_sap_phase3_reconciliation
Revises: 0059_sap_phase2_hardening
Create Date: 2026-11-22

Additive. 0053-0059 are left exactly as audited; this revision replaces ONE function (`sap_admission_guard`).

New tables
  ams_sap_gateway_attempts         append-only log of every gateway call (kind, outcome, timing - never a payload, secret or message)
  ams_sap_reconciliation_runs      one row per reconciliation pass; a partial unique index allows at most one `running`
  ams_sap_reconciliation_findings  de-duplicated findings: at most one OPEN finding per (payment, kind) (partial unique index)
  ams_sap_worker_heartbeat         last-run information per background worker
  ams_sap_admission_reopenings     immutable record of an administrator reopening a rejected admission (who, when, why, rejection snapshot)
New columns
  ams_sap_payments.review_reason          structured reason for `needs_review` (NULL for rows that entered review before this revision)
  ams_sap_semester_admissions.reopen_count   0 for every existing admission
Guard change
  `rejected` stays terminal EXCEPT for an administrator reopening: the status may leave `rejected` only when `reopen_count` rises by exactly
  one AND a matching `ams_sap_admission_reopenings` row (same admission, seq = new count, previous_status 'rejected', same new status)
  exists. `completed` and `cancelled` remain terminal. The unique indexes on admissions are NOT changed: a reopened admission is the same
  row, so it never needs a second admission, obligation or payment.
  `uq_sap_confirmation_one_per_obligation`: at most ONE payment confirmation per fee obligation. The service layer already refuses a second
  confirmation; this makes the database refuse it too, even for a direct write (a duplicate payment can never become a second credit).
Nothing here credits, refunds, reverses or confirms anything. Downgrade restores the 0059 guard and drops everything above, but REFUSES
when any gateway attempt, reconciliation finding/run, worker heartbeat, payment review reason or admission reopening exists, unless the
project's existing explicit override SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 is set (as for 0053-0057). Nothing is deleted to make it succeed.
"""
import importlib.util
import os
from pathlib import Path
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "0060_sap_phase3_reconciliation"
down_revision: Union[str, None] = "0059_sap_phase2_hardening"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_REASONS = ("'late_success_after_expiry','late_success_after_close','amount_mismatch','currency_mismatch','transaction_reference_mismatch',"
            "'transaction_reference_conflict','gateway_contradiction','duplicate_payment','obligation_already_paid','other'")
_APPEND_ONLY = ("ams_sap_gateway_attempts", "ams_sap_admission_reopenings")


def _0059_guard() -> str:
    spec = importlib.util.spec_from_file_location("sap_rev_0059", Path(__file__).with_name("0059_sap_phase2_hardening.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._new_functions()["sap_admission_guard"]


_OLD_TERMINAL = ("  IF OLD.status IN ('completed', 'rejected', 'cancelled') AND NEW.status IS DISTINCT FROM OLD.status THEN\n"
                 "    RAISE EXCEPTION 'SAP integrity: % is a terminal admission status', OLD.status USING ERRCODE = '23000';\n  END IF;\n")
_NEW_TERMINAL = (
    "  IF OLD.status IN ('completed', 'cancelled') AND NEW.status IS DISTINCT FROM OLD.status THEN\n"
    "    RAISE EXCEPTION 'SAP integrity: % is a terminal admission status', OLD.status USING ERRCODE = '23000';\n  END IF;\n"
    "  IF OLD.status = 'rejected' AND NEW.status IS DISTINCT FROM OLD.status THEN\n"
    "    IF NEW.status NOT IN ('applied', 'clearance_approved', 'awaiting_confirmation') OR NEW.reopen_count IS DISTINCT FROM OLD.reopen_count + 1 OR NOT EXISTS (\n"
    "         SELECT 1 FROM ams_sap_admission_reopenings r WHERE r.admission_id = NEW.id AND r.seq = NEW.reopen_count\n"
    "            AND r.previous_status = 'rejected' AND r.new_status = NEW.status) THEN\n"
    "      RAISE EXCEPTION 'SAP integrity: rejected is a terminal admission status unless an administrator reopens it with a recorded reason' USING ERRCODE = '23000';\n"
    "    END IF;\n"
    "  END IF;\n"
    "  IF NEW.reopen_count IS DISTINCT FROM OLD.reopen_count AND NOT (OLD.status = 'rejected' AND NEW.reopen_count = OLD.reopen_count + 1) THEN\n"
    "    RAISE EXCEPTION 'SAP integrity: the reopen count changes only when a rejected admission is reopened' USING ERRCODE = '23000';\n  END IF;\n")


def _new_guard() -> str:
    old = _0059_guard()
    assert old.count(_OLD_TERMINAL) == 1, "0059 sap_admission_guard text changed unexpectedly"
    return old.replace(_OLD_TERMINAL, _NEW_TERMINAL)


def _uuid_pk():
    return sa.Column("id", UUID, primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _ts(name, nullable=False):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable, server_default=None if nullable else sa.func.now())


def upgrade() -> None:
    conn = op.get_bind()
    op.add_column("ams_sap_payments", sa.Column("review_reason", sa.String(40)))
    op.create_check_constraint("ck_sap_payment_review_reason", "ams_sap_payments", f"review_reason IS NULL OR review_reason IN ({_REASONS})")
    op.add_column("ams_sap_semester_admissions", sa.Column("reopen_count", sa.Integer, nullable=False, server_default="0"))

    op.create_table(
        "ams_sap_gateway_attempts", _uuid_pk(),
        sa.Column("payment_id", UUID, sa.ForeignKey("ams_sap_payments.id", ondelete="RESTRICT")),
        sa.Column("gateway_code", sa.String(30), nullable=False), sa.Column("kind", sa.String(20), nullable=False), sa.Column("outcome", sa.String(30), nullable=False),
        sa.Column("error_class", sa.String(60)), sa.Column("status_seen", sa.String(40)),
        sa.Column("tries", sa.Integer, nullable=False, server_default="1"), sa.Column("duration_ms", sa.Integer, nullable=False, server_default="0"),
        sa.Column("source", sa.String(20), nullable=False, server_default="system"), _ts("attempted_at"),
        sa.CheckConstraint("kind IN ('status_query','checkout')", name="ck_sap_attempt_kind"),
        sa.CheckConstraint("outcome IN ('ok','unknown_status','timeout','connection','service_error','rejected','malformed_response','not_configured','error')", name="ck_sap_attempt_outcome"),
    )
    op.create_index("ix_ams_sap_gateway_attempts_payment_id", "ams_sap_gateway_attempts", ["payment_id"])
    op.create_index("ix_sap_attempt_payment_at", "ams_sap_gateway_attempts", ["payment_id", "attempted_at"])

    op.create_table(
        "ams_sap_reconciliation_runs", _uuid_pk(), _ts("started_at"), _ts("finished_at", True),
        sa.Column("status", sa.String(20), nullable=False, server_default="running"), sa.Column("source", sa.String(20), nullable=False, server_default="worker"),
        sa.Column("lookback_days", sa.Integer, nullable=False), sa.Column("gateway_health", sa.String(20)), sa.Column("counts", JSONB), sa.Column("error", sa.String(200)),
        sa.CheckConstraint("status IN ('running','completed','failed','abandoned')", name="ck_sap_recon_status"),
        sa.CheckConstraint("gateway_health IS NULL OR gateway_health IN ('ok','degraded','unavailable','not_checked')", name="ck_sap_recon_health"),
    )
    conn.exec_driver_sql("CREATE UNIQUE INDEX uq_sap_recon_one_running ON ams_sap_reconciliation_runs ((true)) WHERE status = 'running'")

    op.create_table(
        "ams_sap_reconciliation_findings", _uuid_pk(),
        sa.Column("payment_id", UUID, sa.ForeignKey("ams_sap_payments.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("kind", sa.String(40), nullable=False), _ts("first_seen_at"), _ts("last_seen_at"), _ts("resolved_at", True), sa.Column("detail", JSONB),
        sa.CheckConstraint("kind IN ('gateway_unresolved','verification_error','unprocessed_callback','late_success','amount_or_reference_mismatch',"
                           "'duplicate_payment','manual_review','verified_unconfirmed','confirmed_not_admitted')", name="ck_sap_finding_kind"),
    )
    op.create_index("ix_ams_sap_reconciliation_findings_payment_id", "ams_sap_reconciliation_findings", ["payment_id"])
    conn.exec_driver_sql("CREATE UNIQUE INDEX uq_sap_finding_open ON ams_sap_reconciliation_findings (payment_id, kind) WHERE resolved_at IS NULL")

    op.create_table(
        "ams_sap_worker_heartbeat", sa.Column("worker", sa.String(40), primary_key=True),
        _ts("started_at", True), _ts("last_run_at", True), _ts("last_success_at", True), _ts("last_error_at", True), sa.Column("last_error", sa.String(200)),
        sa.Column("run_count", sa.Integer, nullable=False, server_default="0"), sa.Column("error_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("last_counts", JSONB), sa.Column("poll_interval_seconds", sa.Integer), sa.Column("environment", sa.String(20)),
    )

    op.create_table(
        "ams_sap_admission_reopenings", _uuid_pk(),
        sa.Column("admission_id", UUID, sa.ForeignKey("ams_sap_semester_admissions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("seq", sa.Integer, nullable=False),
        sa.Column("reopened_by", UUID, sa.ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False), _ts("reopened_at"),
        sa.Column("remark", sa.Text, nullable=False), sa.Column("previous_status", sa.String(30), nullable=False), sa.Column("new_status", sa.String(30), nullable=False),
        sa.Column("rejected_by", UUID, sa.ForeignKey("ams_users.id", ondelete="RESTRICT")), _ts("rejected_at", True), sa.Column("rejection_remark", sa.Text),
        sa.UniqueConstraint("admission_id", "seq", name="uq_sap_reopening_seq"),
        sa.CheckConstraint("btrim(remark) <> ''", name="ck_sap_reopening_remark"),
        sa.CheckConstraint("previous_status = 'rejected' AND new_status IN ('applied','clearance_approved','awaiting_confirmation')", name="ck_sap_reopening_status"),
    )
    op.create_index("ix_ams_sap_admission_reopenings_admission_id", "ams_sap_admission_reopenings", ["admission_id"])

    conn.exec_driver_sql("CREATE UNIQUE INDEX uq_sap_confirmation_one_per_obligation ON ams_sap_payment_confirmations (obligation_id)")
    for t in _APPEND_ONLY:
        conn.exec_driver_sql(f"CREATE TRIGGER trg_{t}_append_only BEFORE UPDATE OR DELETE ON {t} FOR EACH ROW EXECUTE FUNCTION sap_append_only()")
        conn.exec_driver_sql(f"CREATE TRIGGER trg_{t}_no_truncate BEFORE TRUNCATE ON {t} FOR EACH STATEMENT EXECUTE FUNCTION sap_append_only()")
    conn.exec_driver_sql(_new_guard())


_PROTECTED = (
    ("ams_sap_gateway_attempts", "SELECT count(*) FROM ams_sap_gateway_attempts", "gateway attempt record(s)"),
    ("ams_sap_reconciliation_findings", "SELECT count(*) FROM ams_sap_reconciliation_findings", "reconciliation finding(s)"),
    ("ams_sap_reconciliation_runs", "SELECT count(*) FROM ams_sap_reconciliation_runs", "reconciliation run record(s)"),
    ("ams_sap_worker_heartbeat", "SELECT count(*) FROM ams_sap_worker_heartbeat", "worker heartbeat record(s)"),
    ("ams_sap_payments.review_reason", "SELECT count(*) FROM ams_sap_payments WHERE review_reason IS NOT NULL", "payment(s) with a recorded review reason"),
    ("ams_sap_admission_reopenings", "SELECT count(*) FROM ams_sap_admission_reopenings", "admission reopening record(s)"),
)


def _refuse_if_populated() -> None:
    """Same policy as 0053-0057: a downgrade that would DISCARD recorded data is refused unless SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 is set
    (explicit authorization). Nothing is ever deleted to make a downgrade succeed - with the override the tables and column are simply dropped
    with their contents, exactly as for the earlier SAP revisions."""
    if os.environ.get("SAP_ALLOW_DESTRUCTIVE_DOWNGRADE") == "1":
        return
    conn = op.get_bind()
    for name, sql, what in _PROTECTED:
        n = conn.exec_driver_sql(sql).scalar()
        if n:
            raise RuntimeError(f"Refusing to downgrade: {name} holds {n} {what} (SAP Phase 3 data). "
                               "Set SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 only with explicit authorization.")


def downgrade() -> None:
    conn = op.get_bind()
    _refuse_if_populated()
    conn.exec_driver_sql(_0059_guard())
    conn.exec_driver_sql("DROP INDEX IF EXISTS uq_sap_confirmation_one_per_obligation")
    for t in _APPEND_ONLY:
        conn.exec_driver_sql(f"DROP TRIGGER IF EXISTS trg_{t}_append_only ON {t}")
        conn.exec_driver_sql(f"DROP TRIGGER IF EXISTS trg_{t}_no_truncate ON {t}")
    op.drop_table("ams_sap_admission_reopenings")
    op.drop_table("ams_sap_worker_heartbeat")
    op.drop_table("ams_sap_reconciliation_findings")
    op.drop_table("ams_sap_reconciliation_runs")
    op.drop_table("ams_sap_gateway_attempts")
    op.drop_column("ams_sap_semester_admissions", "reopen_count")
    op.drop_constraint("ck_sap_payment_review_reason", "ams_sap_payments", type_="check")
    op.drop_column("ams_sap_payments", "review_reason")
