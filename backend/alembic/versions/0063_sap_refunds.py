"""SAP Phase 4: refunds (full refunds only) and the `refunded` obligation status

Revision ID: 0063_sap_refunds
Revises: 0062_sap_gateway_reconciliation
Create Date: 2026-11-27

New tables
  ams_sap_refunds           one FULL refund of one online payment, tracked separately from the payment (which is never changed by it)
  ams_sap_refund_decisions  APPEND-ONLY SAP Administrator decisions about refund eligibility (eligible / ineligible / withdrawn) with the remark
  ams_sap_refund_history    APPEND-ONLY history of every refund transition
Database guarantees (trigger `sap_refund_guard`, helper `sap_refund_payment_problem`, helper `sap_user_holds`)
  * only an ONLINE payment with a recorded gateway transaction can be refunded, for EXACTLY its amount (no partial refund exists anywhere);
  * a payment that satisfies an admission obligation (`confirmed`) can be refunded only while that admission is `rejected`; a payment held in
    review needs the gateway-verified success; this is re-checked when Finance initiates (`eligible -> submitting`);
  * the eligibility decision is made by a SAP Administrator, initiation and resolution by the (single) Finance user;
  * one ACTIVE refund per payment (partial unique index: eligible / submitting / succeeded / unknown) - an `unknown` outcome therefore blocks
    every other refund of that payment until it is resolved; `failed` / `withdrawn` free it;
  * a strict transition table; `succeeded`, `failed` and `withdrawn` are terminal; gateway ids and resolutions are recorded once.
Obligation status `refunded` (guard `sap_obligation_guard` replaced): `paid -> refunded` only after a SUCCEEDED refund of the obligation's confirmed
payment while the admission is rejected. The original obligation, its payment, confirmation and the refund all stay on the admission; a refunded
obligation is history, so `uq_sap_obligation_one_per_admission` now ignores `refunded` as well as `cancelled` and the reopened admission can get a
FRESH obligation. Nothing is deleted or reassigned.

Downgrade: refused while any refund, refund decision/history row or `refunded` obligation exists, unless SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 (the
project's existing explicit override; the refunded obligations are then cancelled, never deleted).
"""
import importlib.util
import os
import re
from pathlib import Path
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0063_sap_refunds"
down_revision: Union[str, None] = "0062_sap_gateway_reconciliation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_APPEND_ONLY = ("ams_sap_refund_decisions", "ams_sap_refund_history")

_USER_HOLDS = """CREATE OR REPLACE FUNCTION sap_user_holds(p_user uuid, p_role text) RETURNS boolean LANGUAGE sql STABLE AS
$$ SELECT EXISTS (SELECT 1 FROM ams_users WHERE id = p_user AND role::text = p_role)
       OR EXISTS (SELECT 1 FROM ams_user_role_assignments WHERE user_id = p_user AND role::text = p_role) $$"""

_PAYMENT_PROBLEM = """CREATE OR REPLACE FUNCTION sap_refund_payment_problem(p_payment uuid) RETURNS text LANGUAGE plpgsql STABLE AS $$
DECLARE p record; adm text;
BEGIN
  SELECT * INTO p FROM ams_sap_payments WHERE id = p_payment;
  IF p.id IS NULL OR p.method <> 'online' OR p.gateway_code IS NULL OR p.gateway_txn_ref IS NULL THEN
    RETURN 'only an online payment with a recorded gateway transaction can be refunded';
  END IF;
  IF p.status = 'confirmed' THEN
    SELECT a.status INTO adm FROM ams_sap_fee_obligations ob JOIN ams_sap_semester_admissions a ON a.id = ob.admission_id WHERE ob.id = p.obligation_id;
    IF adm IS DISTINCT FROM 'rejected' THEN
      RETURN 'a payment that satisfies an admission can be refunded only while that admission is rejected';
    END IF;
    RETURN NULL;
  ELSIF p.status = 'needs_review' THEN
    IF NOT EXISTS (SELECT 1 FROM ams_sap_gateway_verifications WHERE payment_id = p.id AND outcome = 'accepted') THEN
      RETURN 'a payment held in review can be refunded only when the gateway verified its success';
    END IF;
    RETURN NULL;
  END IF;
  RETURN 'only a confirmed payment, or a payment held in review, can be refunded';
END $$"""

_REFUND_GUARD = """CREATE OR REPLACE FUNCTION sap_refund_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE p record; problem text;
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: a refund cannot be deleted' USING ERRCODE = '23000';
  END IF;
  IF TG_OP = 'INSERT' THEN
    SELECT * INTO p FROM ams_sap_payments WHERE id = NEW.payment_id;
    problem := sap_refund_payment_problem(NEW.payment_id);
    IF problem IS NOT NULL THEN RAISE EXCEPTION 'SAP integrity: %', problem USING ERRCODE = '23000'; END IF;
    IF NEW.amount <> p.amount OR NEW.currency <> p.currency THEN
      RAISE EXCEPTION 'SAP integrity: only a FULL refund of the payment amount is allowed (partial refunds do not exist)' USING ERRCODE = '23000';
    END IF;
    IF NEW.gateway_code IS DISTINCT FROM p.gateway_code OR NEW.is_simulated <> p.is_simulated THEN
      RAISE EXCEPTION 'SAP integrity: a refund uses the gateway of its payment' USING ERRCODE = '23000';
    END IF;
    IF NEW.is_simulated AND NOT sap_env_allows_simulator() THEN
      RAISE EXCEPTION 'SAP integrity: simulated refunds are not allowed in this environment' USING ERRCODE = '23000';
    END IF;
    IF NEW.status <> 'eligible' OR NEW.initiated_by IS NOT NULL OR NEW.resolution IS NOT NULL THEN
      RAISE EXCEPTION 'SAP integrity: a refund starts as eligible' USING ERRCODE = '23000';
    END IF;
    IF NOT sap_user_holds(NEW.eligible_by, 'SAP_ADMIN') THEN
      RAISE EXCEPTION 'SAP integrity: refund eligibility is decided by a SAP Administrator' USING ERRCODE = '23000';
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.payment_id IS DISTINCT FROM OLD.payment_id OR NEW.amount IS DISTINCT FROM OLD.amount OR NEW.currency IS DISTINCT FROM OLD.currency
     OR NEW.merc_refund_ref_no IS DISTINCT FROM OLD.merc_refund_ref_no OR NEW.gateway_code IS DISTINCT FROM OLD.gateway_code
     OR NEW.is_simulated IS DISTINCT FROM OLD.is_simulated OR NEW.reason IS DISTINCT FROM OLD.reason OR NEW.eligible_by IS DISTINCT FROM OLD.eligible_by
     OR NEW.eligible_at IS DISTINCT FROM OLD.eligible_at OR NEW.eligible_remark IS DISTINCT FROM OLD.eligible_remark OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'SAP integrity: a refund''s payment, amount, reference, reason and eligibility decision are immutable' USING ERRCODE = '23000';
  END IF;
  IF OLD.gateway_refund_id IS NOT NULL AND NEW.gateway_refund_id IS DISTINCT FROM OLD.gateway_refund_id THEN
    RAISE EXCEPTION 'SAP integrity: the gateway refund id is recorded once' USING ERRCODE = '23000';
  END IF;
  IF OLD.resolution IS NOT NULL AND (NEW.resolution IS DISTINCT FROM OLD.resolution OR NEW.resolved_by IS DISTINCT FROM OLD.resolved_by
                                     OR NEW.resolution_remark IS DISTINCT FROM OLD.resolution_remark) THEN
    RAISE EXCEPTION 'SAP integrity: a refund resolution is recorded once' USING ERRCODE = '23000';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status THEN
    IF (OLD.status || '>' || NEW.status) NOT IN ('eligible>submitting', 'eligible>withdrawn', 'submitting>succeeded', 'submitting>failed',
                                                  'submitting>unknown', 'unknown>succeeded', 'unknown>failed') THEN
      RAISE EXCEPTION 'SAP integrity: invalid refund status change % -> %', OLD.status, NEW.status USING ERRCODE = '23000';
    END IF;
    IF NEW.status = 'submitting' THEN
      IF NEW.initiated_by IS NULL OR NOT sap_user_holds(NEW.initiated_by, 'SAP_FINANCE') THEN
        RAISE EXCEPTION 'SAP integrity: a refund is initiated by Finance & Accounts' USING ERRCODE = '23000';
      END IF;
      problem := sap_refund_payment_problem(NEW.payment_id);
      IF problem IS NOT NULL THEN RAISE EXCEPTION 'SAP integrity: %', problem USING ERRCODE = '23000'; END IF;
    END IF;
    IF NEW.status IN ('succeeded', 'failed') AND NEW.completed_at IS NULL THEN
      RAISE EXCEPTION 'SAP integrity: a completed refund records its completion time' USING ERRCODE = '23000';
    END IF;
    IF NEW.resolution IS NOT NULL AND (OLD.status <> 'unknown' OR NOT sap_user_holds(NEW.resolved_by, 'SAP_FINANCE')) THEN
      RAISE EXCEPTION 'SAP integrity: only Finance & Accounts resolves an unknown refund outcome' USING ERRCODE = '23000';
    END IF;
  ELSIF NEW.resolution IS DISTINCT FROM OLD.resolution THEN
    RAISE EXCEPTION 'SAP integrity: a resolution is recorded together with the status change' USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END $$"""


def _mod(name: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _0058_function(name: str) -> str:
    for f in _mod("0058_sap_integrity_triggers")._FUNCTIONS:
        m = re.match(r"CREATE OR REPLACE FUNCTION (\w+)", f)
        if m and m.group(1) == name:
            return f
    raise RuntimeError(name)


def _obligation_guard_new() -> str:
    f = _0058_function("sap_obligation_guard")
    old_t = "NOT IN ('issued>paid', 'issued>cancelled')"
    old_c = "    IF NEW.status = 'cancelled' AND EXISTS (SELECT 1 FROM ams_sap_payments WHERE obligation_id = NEW.id"
    assert f.count(old_t) == 1 and f.count(old_c) == 1, "0058 sap_obligation_guard text changed unexpectedly"
    f = f.replace(old_t, "NOT IN ('issued>paid', 'issued>cancelled', 'paid>refunded')")
    return f.replace(old_c, """    IF NEW.status = 'refunded' AND NOT (
         EXISTS (SELECT 1 FROM ams_sap_refunds r JOIN ams_sap_payments pay ON pay.id = r.payment_id
                  WHERE pay.obligation_id = NEW.id AND r.status = 'succeeded' AND pay.status = 'confirmed')
         AND EXISTS (SELECT 1 FROM ams_sap_semester_admissions a WHERE a.id = NEW.admission_id AND a.status = 'rejected')) THEN
      RAISE EXCEPTION 'SAP integrity: an obligation is marked refunded only after a successful refund of its confirmed payment, while the admission is rejected' USING ERRCODE = '23000';
    END IF;
""" + old_c)


def _id():
    return sa.Column("id", UUID, primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _ts(name, nullable=True):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable, server_default=None if nullable else sa.func.now())


def _fk(name, target, nullable=False):
    return sa.Column(name, UUID, sa.ForeignKey(target, ondelete="RESTRICT"), nullable=nullable)


def upgrade() -> None:
    conn = op.get_bind()
    conn.exec_driver_sql(_USER_HOLDS)
    conn.exec_driver_sql(_PAYMENT_PROBLEM)

    op.create_table(
        "ams_sap_refunds", _id(), _fk("payment_id", "ams_sap_payments.id"),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False), sa.Column("currency", sa.String(3), nullable=False, server_default="INR"),
        sa.Column("status", sa.String(20), nullable=False, server_default="eligible"), sa.Column("reason", sa.String(30), nullable=False),
        sa.Column("merc_refund_ref_no", sa.String(100), nullable=False, unique=True), sa.Column("gateway_code", sa.String(30), nullable=False),
        sa.Column("is_simulated", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("gateway_refund_id", sa.String(100)), sa.Column("gateway_refund_status", sa.String(30)), _ts("gateway_refund_date"),
        _fk("eligible_by", "ams_users.id"), _ts("eligible_at", False), sa.Column("eligible_remark", sa.Text, nullable=False),
        _fk("initiated_by", "ams_users.id", True), _ts("initiated_at"), _ts("completed_at"), _ts("last_checked_at"), _ts("next_check_at"),
        _fk("resolved_by", "ams_users.id", True), _ts("resolved_at"), sa.Column("resolution", sa.String(30)), sa.Column("resolution_remark", sa.Text),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"), _ts("created_at", False), _ts("updated_at", False),
        sa.CheckConstraint("status IN ('eligible','submitting','succeeded','failed','unknown','withdrawn')", name="ck_sap_refund_status"),
        sa.CheckConstraint("reason IN ('admission_rejected','duplicate_payment','late_success','other')", name="ck_sap_refund_reason"),
        sa.CheckConstraint("amount > 0 AND currency = 'INR'", name="ck_sap_refund_amount"),
        sa.CheckConstraint("btrim(eligible_remark) <> ''", name="ck_sap_refund_remark"),
        sa.CheckConstraint("merc_refund_ref_no ~ '^[A-Za-z0-9_:-]{1,100}$'", name="ck_sap_refund_ref"),
        sa.CheckConstraint("resolution IS NULL OR resolution IN ('confirmed_refunded','confirmed_not_created')", name="ck_sap_refund_resolution"),
        sa.CheckConstraint("(resolution IS NULL) = (resolved_by IS NULL) AND (resolution IS NULL) = (resolved_at IS NULL)", name="ck_sap_refund_resolved"),
        sa.CheckConstraint("resolution IS NULL OR (resolution_remark IS NOT NULL AND btrim(resolution_remark) <> '')", name="ck_sap_refund_resolution_remark"),
    )
    op.create_index("ix_ams_sap_refunds_payment_id", "ams_sap_refunds", ["payment_id"])
    op.create_index("ix_sap_refund_status_next", "ams_sap_refunds", ["status", "next_check_at"])
    conn.exec_driver_sql("CREATE UNIQUE INDEX uq_sap_refund_one_active ON ams_sap_refunds (payment_id) WHERE status IN ('eligible','submitting','succeeded','unknown')")

    op.create_table(
        "ams_sap_refund_decisions", _id(), _fk("payment_id", "ams_sap_payments.id"), _fk("refund_id", "ams_sap_refunds.id", True),
        sa.Column("decision", sa.String(15), nullable=False), sa.Column("reason", sa.String(30)), sa.Column("remark", sa.Text, nullable=False),
        _fk("decided_by", "ams_users.id"), _ts("decided_at", False),
        sa.CheckConstraint("decision IN ('eligible','ineligible','withdrawn')", name="ck_sap_refund_decision"),
        sa.CheckConstraint("btrim(remark) <> ''", name="ck_sap_refund_decision_remark"),
    )
    op.create_index("ix_ams_sap_refund_decisions_payment_id", "ams_sap_refund_decisions", ["payment_id"])
    op.create_table(
        "ams_sap_refund_history", _id(), sa.Column("seq", sa.BigInteger, sa.Identity(), nullable=False, unique=True), _fk("refund_id", "ams_sap_refunds.id"),
        sa.Column("from_status", sa.String(20)), sa.Column("to_status", sa.String(20), nullable=False), sa.Column("actor_type", sa.String(20), nullable=False),
        _fk("actor_id", "ams_users.id", True), sa.Column("reason", sa.Text), _ts("at", False),
        sa.CheckConstraint("actor_type IN ('admin','finance','system','reconciler','gateway')", name="ck_sap_refund_history_actor"),
    )
    op.create_index("ix_ams_sap_refund_history_refund_id", "ams_sap_refund_history", ["refund_id"])

    conn.exec_driver_sql(_REFUND_GUARD)
    conn.exec_driver_sql("CREATE TRIGGER trg_ams_sap_refunds_guard BEFORE INSERT OR UPDATE OR DELETE ON ams_sap_refunds FOR EACH ROW EXECUTE FUNCTION sap_refund_guard()")
    for t in _APPEND_ONLY:
        conn.exec_driver_sql(f"CREATE TRIGGER trg_{t}_append_only BEFORE UPDATE OR DELETE ON {t} FOR EACH ROW EXECUTE FUNCTION sap_append_only()")
        conn.exec_driver_sql(f"CREATE TRIGGER trg_{t}_no_truncate BEFORE TRUNCATE ON {t} FOR EACH STATEMENT EXECUTE FUNCTION sap_append_only()")

    # obligations: the `refunded` status and one LIVE obligation per admission
    op.drop_constraint("ck_sap_obligation_status", "ams_sap_fee_obligations", type_="check")
    op.create_check_constraint("ck_sap_obligation_status", "ams_sap_fee_obligations", "status IN ('issued','paid','cancelled','refunded')")
    conn.exec_driver_sql("DROP INDEX uq_sap_obligation_one_per_admission")
    conn.exec_driver_sql("CREATE UNIQUE INDEX uq_sap_obligation_one_per_admission ON ams_sap_fee_obligations (admission_id) WHERE status NOT IN ('cancelled','refunded')")
    conn.exec_driver_sql(_obligation_guard_new())


_PROTECTED = (
    ("ams_sap_refunds", "SELECT count(*) FROM ams_sap_refunds", "refund record(s)"),
    ("ams_sap_refund_decisions", "SELECT count(*) FROM ams_sap_refund_decisions", "refund decision record(s)"),
    ("ams_sap_refund_history", "SELECT count(*) FROM ams_sap_refund_history", "refund history record(s)"),
    ("ams_sap_fee_obligations (refunded)", "SELECT count(*) FROM ams_sap_fee_obligations WHERE status = 'refunded'", "refunded obligation(s)"),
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
    conn.exec_driver_sql(_0058_function("sap_obligation_guard"))
    if override:                                   # refunded obligations are CANCELLED (never deleted) so the old one-live-obligation index holds
        conn.exec_driver_sql("ALTER TABLE ams_sap_fee_obligations DISABLE TRIGGER trg_ams_sap_fee_obligations_guard")
        conn.exec_driver_sql("UPDATE ams_sap_fee_obligations SET status = 'cancelled' WHERE status = 'refunded'")
        conn.exec_driver_sql("ALTER TABLE ams_sap_fee_obligations ENABLE TRIGGER trg_ams_sap_fee_obligations_guard")
    conn.exec_driver_sql("DROP INDEX uq_sap_obligation_one_per_admission")
    conn.exec_driver_sql("CREATE UNIQUE INDEX uq_sap_obligation_one_per_admission ON ams_sap_fee_obligations (admission_id) WHERE status <> 'cancelled'")
    op.drop_constraint("ck_sap_obligation_status", "ams_sap_fee_obligations", type_="check")
    op.create_check_constraint("ck_sap_obligation_status", "ams_sap_fee_obligations", "status IN ('issued','paid','cancelled')")
    for t in _APPEND_ONLY:
        conn.exec_driver_sql(f"DROP TRIGGER IF EXISTS trg_{t}_append_only ON {t}")
        conn.exec_driver_sql(f"DROP TRIGGER IF EXISTS trg_{t}_no_truncate ON {t}")
    conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_ams_sap_refunds_guard ON ams_sap_refunds")
    op.drop_table("ams_sap_refund_history")
    op.drop_table("ams_sap_refund_decisions")
    op.drop_table("ams_sap_refunds")
    for f in ("sap_refund_guard()", "sap_refund_payment_problem(uuid)", "sap_user_holds(uuid, text)"):
        conn.exec_driver_sql(f"DROP FUNCTION IF EXISTS {f}")
