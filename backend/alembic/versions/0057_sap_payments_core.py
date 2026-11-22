"""SAP Phase 2, slice 5: payments, gateway verification, offline evidence and payment confirmation

Revision ID: 0057_sap_payments_core
Revises: 0056_sap_fee_obligations
Create Date: 2026-11-20

The payment core, in separate concerns that must never be conflated:
  * `ams_sap_payments`               the FINANCIAL record (online transaction or offline claim) and its status
  * `ams_sap_payment_events`         append-only log of every gateway / return / reconcile message (dedupe_key unique)
  * `ams_sap_payment_status_history` append-only status transitions with actor
  * `ams_sap_gateway_verifications`  append-only authoritative server-side verification of an online payment
  * `ams_sap_payment_evidence`       immutable versions of offline proof (status derived from its reviews)
  * `ams_sap_payment_evidence_reviews` append-only decisions (accepted / returned / rejected)
  * `ams_sap_payment_confirmations`  the SAP administrator's explicit confirmation — the only thing that satisfies the admission

One OPEN payment per obligation (partial unique index) enforces full-payment-only. `is_simulated` is tied to gateway_code='simulator'
by a CHECK. Refunds, reconciliation runs, adjustments and imports are deferred to `0059` (not part of this revision).

Foreign keys (verified against the current models): ams_users (existing); ams_sap_fee_obligations (0056); ams_sap_files (0055). All RESTRICT.
Downgrade refuses to drop populated tables unless SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1.
"""
import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "0057_sap_payments_core"
down_revision: Union[str, None] = "0056_sap_fee_obligations"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = ("ams_sap_payment_confirmations", "ams_sap_payment_evidence_reviews", "ams_sap_payment_evidence",
           "ams_sap_gateway_verifications", "ams_sap_payment_status_history", "ams_sap_payment_events", "ams_sap_payments")
_OPEN = "'created','initiated','pending','gateway_verified','awaiting_evidence','awaiting_offline_review'"


def _id():
    return sa.Column("id", UUID, primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _fk(name, target, nullable=False):
    return sa.Column(name, UUID, sa.ForeignKey(target, ondelete="RESTRICT"), nullable=nullable)


def _ts(name, nullable=False):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable, server_default=None if nullable else sa.func.now())


def _refuse_if_populated(tables):
    if os.environ.get("SAP_ALLOW_DESTRUCTIVE_DOWNGRADE") == "1":
        return
    bind = op.get_bind()
    for t in tables:
        n = bind.execute(sa.text(f"SELECT count(*) FROM {t}")).scalar()
        if n:
            raise RuntimeError(f"Refusing to downgrade: {t} holds {n} row(s) of SAP financial data. "
                               "Set SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 only with explicit authorization.")


def upgrade() -> None:
    op.create_table(
        "ams_sap_payments", _id(),
        _fk("obligation_id", "ams_sap_fee_obligations.id"), _fk("student_id", "ams_users.id"),
        sa.Column("method", sa.String(10), nullable=False), sa.Column("status", sa.String(30), nullable=False),
        sa.Column("gateway_code", sa.String(30)), sa.Column("is_simulated", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("merchant_order_ref", sa.String(64), nullable=False, unique=True), sa.Column("gateway_txn_ref", sa.String(100)),
        sa.Column("idempotency_key", sa.String(100), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False), sa.Column("currency", sa.String(3), nullable=False, server_default="INR"),
        _ts("initiated_at", True), _ts("expires_at", True), _ts("verified_at", True), _ts("last_verify_attempt_at", True), _ts("confirmed_at", True),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"), _ts("created_at"), _ts("updated_at"),
        sa.UniqueConstraint("obligation_id", "idempotency_key", name="uq_sap_payment_idempotency"),
        sa.CheckConstraint("method IN ('online','offline')", name="ck_sap_payment_method"),
        sa.CheckConstraint(
            "status IN ('created','initiated','pending','gateway_verified','awaiting_evidence','awaiting_offline_review',"
            "'confirmed','rejected','failed','cancelled','expired','needs_review')", name="ck_sap_payment_status"),
        sa.CheckConstraint("amount > 0 AND currency = 'INR'", name="ck_sap_payment_amount"),
        sa.CheckConstraint("(method = 'online') = (gateway_code IS NOT NULL)", name="ck_sap_payment_gateway_by_method"),
        sa.CheckConstraint("is_simulated = COALESCE(gateway_code = 'simulator', false)", name="ck_sap_payment_simulated_flag"),
    )
    op.create_index("ix_ams_sap_payments_obligation_id", "ams_sap_payments", ["obligation_id"])
    op.create_index("ix_ams_sap_payments_student_id", "ams_sap_payments", ["student_id"])
    op.create_index("ix_sap_payment_status_created", "ams_sap_payments", ["status", "created_at"])
    op.create_index("uq_sap_payment_gateway_txn", "ams_sap_payments", ["gateway_code", "gateway_txn_ref"], unique=True,
                    postgresql_where=sa.text("gateway_txn_ref IS NOT NULL"))
    op.create_index("uq_sap_payment_one_open", "ams_sap_payments", ["obligation_id"], unique=True, postgresql_where=sa.text(f"status IN ({_OPEN})"))

    op.create_table(
        "ams_sap_payment_events", _id(),
        _fk("payment_id", "ams_sap_payments.id", True), sa.Column("gateway_code", sa.String(30), nullable=False),
        sa.Column("source", sa.String(20), nullable=False), sa.Column("event_kind", sa.String(40), nullable=False),
        sa.Column("merchant_order_ref", sa.String(64)), sa.Column("sanitized_payload", JSONB), sa.Column("raw_body_sha256", sa.String(64)),
        sa.Column("signature_state", sa.String(20), nullable=False), sa.Column("dedupe_key", sa.String(64), nullable=False, unique=True),
        sa.Column("outcome", sa.String(30)), _ts("received_at"), _ts("processed_at", True),
        sa.CheckConstraint("source IN ('callback','return','status_query','reconcile','admin','simulator')", name="ck_sap_event_source"),
        sa.CheckConstraint("signature_state IN ('valid','invalid','not_applicable')", name="ck_sap_event_signature"),
    )
    op.create_index("ix_ams_sap_payment_events_payment_id", "ams_sap_payment_events", ["payment_id"])

    op.create_table(
        "ams_sap_payment_status_history", _id(),
        sa.Column("seq", sa.BigInteger, sa.Identity(), nullable=False, unique=True),
        _fk("payment_id", "ams_sap_payments.id"), sa.Column("from_status", sa.String(30)), sa.Column("to_status", sa.String(30), nullable=False),
        sa.Column("actor_type", sa.String(20), nullable=False), _fk("actor_id", "ams_users.id", True), sa.Column("reason", sa.Text),
        _fk("event_id", "ams_sap_payment_events.id", True), _ts("at"),
        sa.CheckConstraint("actor_type IN ('student','admin','system','gateway','reconciler')", name="ck_sap_history_actor"),
    )
    op.create_index("ix_ams_sap_payment_status_history_payment_id", "ams_sap_payment_status_history", ["payment_id"])

    op.create_table(
        "ams_sap_gateway_verifications", _id(),
        _fk("payment_id", "ams_sap_payments.id"), _fk("event_id", "ams_sap_payment_events.id", True),
        sa.Column("signature_valid", sa.Boolean), sa.Column("status_query_status", sa.String(30), nullable=False), _ts("status_query_at"),
        sa.Column("gateway_txn_ref", sa.String(100)), sa.Column("gateway_amount", sa.Numeric(12, 2)), sa.Column("gateway_currency", sa.String(3)),
        sa.Column("raw_response_sha256", sa.String(64)), sa.Column("sanitized_response", JSONB), sa.Column("outcome", sa.String(30), nullable=False),
        _ts("verified_at"),
        sa.CheckConstraint("outcome IN ('accepted','mismatch','not_success','unknown')", name="ck_sap_verification_outcome"),
    )
    op.create_index("ix_ams_sap_gateway_verifications_payment_id", "ams_sap_gateway_verifications", ["payment_id"])

    op.create_table(
        "ams_sap_payment_evidence", _id(),
        _fk("payment_id", "ams_sap_payments.id"), sa.Column("version_no", sa.Integer, nullable=False), _fk("file_id", "ams_sap_files.id"),
        sa.Column("declared_reference", sa.String(100)), sa.Column("student_note", sa.Text), _fk("submitted_by", "ams_users.id"), _ts("submitted_at"),
        sa.UniqueConstraint("payment_id", "version_no", name="uq_sap_evidence_version"),
        sa.UniqueConstraint("file_id", name="uq_sap_evidence_file"),
    )
    op.create_index("ix_ams_sap_payment_evidence_payment_id", "ams_sap_payment_evidence", ["payment_id"])

    op.create_table(
        "ams_sap_payment_evidence_reviews", _id(),
        _fk("evidence_id", "ams_sap_payment_evidence.id"), sa.Column("decision", sa.String(20), nullable=False), sa.Column("remark", sa.Text),
        sa.Column("verified_against_records", sa.Boolean, nullable=False, server_default=sa.false()), _fk("reviewed_by", "ams_users.id"), _ts("reviewed_at"),
        sa.UniqueConstraint("evidence_id", name="uq_sap_evidence_one_decision"),
        sa.CheckConstraint("decision IN ('accepted','returned','rejected')", name="ck_sap_evidence_decision"),
        sa.CheckConstraint("decision = 'accepted' OR (remark IS NOT NULL AND btrim(remark) <> '')", name="ck_sap_evidence_remark"),
        sa.CheckConstraint("decision <> 'accepted' OR verified_against_records", name="ck_sap_evidence_attested"),
    )

    op.create_table(
        "ams_sap_payment_confirmations", _id(),
        _fk("payment_id", "ams_sap_payments.id"), _fk("obligation_id", "ams_sap_fee_obligations.id"), _fk("confirmed_by", "ams_users.id"), _ts("confirmed_at"),
        sa.Column("basis", sa.String(30), nullable=False), _fk("verification_id", "ams_sap_gateway_verifications.id", True),
        _fk("evidence_id", "ams_sap_payment_evidence.id", True), sa.Column("remark", sa.Text),
        sa.UniqueConstraint("payment_id", name="uq_sap_confirmation_payment"),
        sa.CheckConstraint("basis IN ('gateway_verification','offline_records_review')", name="ck_sap_confirmation_basis"),
        sa.CheckConstraint(
            "(basis = 'gateway_verification' AND verification_id IS NOT NULL AND evidence_id IS NULL) OR "
            "(basis = 'offline_records_review' AND evidence_id IS NOT NULL AND verification_id IS NULL)", name="ck_sap_confirmation_basis_ref"),
    )


def downgrade() -> None:
    _refuse_if_populated(_TABLES)
    for t in _TABLES:
        op.drop_table(t)
