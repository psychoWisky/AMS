"""SAP Phase 4: Finance & Accounts requests (reopening clearance, manual-expiry confirmation) and their database enforcement

Revision ID: 0064_sap_finance_requests
Revises: 0063_sap_refunds
Create Date: 2026-11-27

`ams_sap_finance_requests`: a SAP Administrator's request that Finance & Accounts clear a reopening of a paid admission (`reopen_clearance`) or
confirm the manual expiry of an unresolved online payment (`expiry_confirmation`). Each is bound (`bound` JSONB) to the exact payment/admission state
at request time; Finance explicitly approves or rejects; the decision is written once; an approved request is CONSUMED exactly once.
Guard `sap_finreq_guard`: requester holds SAP_ADMIN, decider holds SAP_FINANCE (and is not the requester), consumer holds SAP_ADMIN; strict
transitions (pending -> approved|rejected|withdrawn, approved -> consumed|withdrawn); every field except the decision/consumption is immutable.
Indexes: ONE open (pending/approved) clearance per admission, ONE open expiry confirmation per payment, and a clearance can be consumed for a given
reopening sequence only once.

`ams_sap_payment_status_history.finance_request_id` + trigger `sap_history_expiry_guard`: a history row recording an ADMINISTRATOR moving an
unresolved online payment to `expired` must reference a consumed, approved Finance expiry confirmation for that very payment - so the requirement is
enforced in the database, not only in the service.

Admission guard `sap_admission_guard` (0060 version, replaced): (1) leaving `rejected` for an admission that has a `paid` or `refunded` obligation
requires an approved Finance clearance CONSUMED for this very reopening (`reopen_count`); (2) completion looks at the admission's LIVE obligation,
ignoring `refunded` (history) as well as `cancelled`.

Downgrade: refused while any Finance request, or any history row referencing one, exists, unless SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1; the 0060 admission
guard is restored. Nothing is deleted without the override.
"""
import importlib.util
import os
from pathlib import Path
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "0064_sap_finance_requests"
down_revision: Union[str, None] = "0063_sap_refunds"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_FINREQ_GUARD = """CREATE OR REPLACE FUNCTION sap_finreq_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE p record; a record;
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: a Finance request cannot be deleted' USING ERRCODE = '23000';
  END IF;
  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'pending' OR NEW.decision IS NOT NULL OR NEW.consumed_at IS NOT NULL OR NEW.reopen_seq IS NOT NULL THEN
      RAISE EXCEPTION 'SAP integrity: a Finance request starts pending' USING ERRCODE = '23000';
    END IF;
    IF NOT sap_user_holds(NEW.requested_by, 'SAP_ADMIN') THEN
      RAISE EXCEPTION 'SAP integrity: a Finance request is raised by a SAP Administrator' USING ERRCODE = '23000';
    END IF;
    SELECT * INTO p FROM ams_sap_payments WHERE id = NEW.payment_id;
    IF NEW.kind = 'reopen_clearance' THEN
      SELECT * INTO a FROM ams_sap_semester_admissions WHERE id = NEW.admission_id;
      IF a.id IS NULL OR a.status <> 'rejected' THEN
        RAISE EXCEPTION 'SAP integrity: a reopening clearance concerns a rejected admission' USING ERRCODE = '23000';
      END IF;
      IF NOT EXISTS (SELECT 1 FROM ams_sap_fee_obligations ob WHERE ob.id = p.obligation_id AND ob.admission_id = NEW.admission_id) THEN
        RAISE EXCEPTION 'SAP integrity: the payment must belong to the admission' USING ERRCODE = '23000';
      END IF;
    ELSE
      IF p.id IS NULL OR p.method <> 'online' OR p.status NOT IN ('created', 'initiated', 'pending') THEN
        RAISE EXCEPTION 'SAP integrity: an expiry confirmation concerns an unresolved online payment' USING ERRCODE = '23000';
      END IF;
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.kind IS DISTINCT FROM OLD.kind OR NEW.payment_id IS DISTINCT FROM OLD.payment_id OR NEW.admission_id IS DISTINCT FROM OLD.admission_id
     OR NEW.requested_by IS DISTINCT FROM OLD.requested_by OR NEW.requested_at IS DISTINCT FROM OLD.requested_at
     OR NEW.request_remark IS DISTINCT FROM OLD.request_remark OR NEW.bound IS DISTINCT FROM OLD.bound THEN
    RAISE EXCEPTION 'SAP integrity: a Finance request''s subject, remark and bound state are immutable' USING ERRCODE = '23000';
  END IF;
  IF OLD.decision IS NOT NULL AND (NEW.decision IS DISTINCT FROM OLD.decision OR NEW.decided_by IS DISTINCT FROM OLD.decided_by
        OR NEW.decided_at IS DISTINCT FROM OLD.decided_at OR NEW.decision_remark IS DISTINCT FROM OLD.decision_remark) THEN
    RAISE EXCEPTION 'SAP integrity: a Finance decision is immutable' USING ERRCODE = '23000';
  END IF;
  IF OLD.consumed_at IS NOT NULL AND (NEW.consumed_at IS DISTINCT FROM OLD.consumed_at OR NEW.consumed_by IS DISTINCT FROM OLD.consumed_by
        OR NEW.consumed_ref IS DISTINCT FROM OLD.consumed_ref OR NEW.reopen_seq IS DISTINCT FROM OLD.reopen_seq OR NEW.status IS DISTINCT FROM OLD.status) THEN
    RAISE EXCEPTION 'SAP integrity: a consumed Finance request is final' USING ERRCODE = '23000';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status THEN
    IF (OLD.status || '>' || NEW.status) NOT IN ('pending>approved', 'pending>rejected', 'pending>withdrawn', 'approved>consumed', 'approved>withdrawn') THEN
      RAISE EXCEPTION 'SAP integrity: invalid Finance request status change % -> %', OLD.status, NEW.status USING ERRCODE = '23000';
    END IF;
    IF NEW.status IN ('approved', 'rejected') THEN
      IF NEW.decided_by IS NULL OR NOT sap_user_holds(NEW.decided_by, 'SAP_FINANCE') OR NEW.decided_by = NEW.requested_by THEN
        RAISE EXCEPTION 'SAP integrity: a Finance request is decided by Finance & Accounts' USING ERRCODE = '23000';
      END IF;
    END IF;
    IF NEW.status = 'consumed' THEN
      IF NEW.consumed_by IS NULL OR NOT sap_user_holds(NEW.consumed_by, 'SAP_ADMIN') THEN
        RAISE EXCEPTION 'SAP integrity: an approved Finance request is consumed by a SAP Administrator' USING ERRCODE = '23000';
      END IF;
      IF NEW.kind = 'reopen_clearance' AND NEW.reopen_seq IS NULL THEN
        RAISE EXCEPTION 'SAP integrity: a clearance is consumed for a specific reopening' USING ERRCODE = '23000';
      END IF;
    END IF;
  ELSIF NEW.decision IS DISTINCT FROM OLD.decision OR NEW.decided_by IS DISTINCT FROM OLD.decided_by OR NEW.consumed_at IS DISTINCT FROM OLD.consumed_at
        OR NEW.reopen_seq IS DISTINCT FROM OLD.reopen_seq THEN
    RAISE EXCEPTION 'SAP integrity: a decision or consumption is recorded together with the status change' USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END $$"""

_HISTORY_GUARD = """CREATE OR REPLACE FUNCTION sap_history_expiry_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.actor_type = 'admin' AND NEW.to_status = 'expired' AND NEW.from_status IN ('created', 'initiated', 'pending') THEN
    IF NEW.finance_request_id IS NULL OR NOT EXISTS (
         SELECT 1 FROM ams_sap_finance_requests fr WHERE fr.id = NEW.finance_request_id AND fr.kind = 'expiry_confirmation'
            AND fr.payment_id = NEW.payment_id AND fr.status = 'consumed' AND fr.decision = 'approved') THEN
      RAISE EXCEPTION 'SAP integrity: an administrator expires an unresolved online payment only with a Finance & Accounts confirmation consumed for that payment' USING ERRCODE = '23000';
    END IF;
  END IF;
  RETURN NEW;
END $$"""

_OLD_COMPLETION = "SELECT * INTO ob FROM ams_sap_fee_obligations WHERE admission_id = NEW.id AND status <> 'cancelled';"
_NEW_COMPLETION = "SELECT * INTO ob FROM ams_sap_fee_obligations WHERE admission_id = NEW.id AND status NOT IN ('cancelled', 'refunded');"
_REOPEN_TAIL = ("unless an administrator reopens it with a recorded reason' USING ERRCODE = '23000';\n    END IF;\n")
_FINANCE_CHECK = """    IF EXISTS (SELECT 1 FROM ams_sap_fee_obligations fo WHERE fo.admission_id = NEW.id AND fo.status IN ('paid', 'refunded')) AND NOT EXISTS (
         SELECT 1 FROM ams_sap_finance_requests fr WHERE fr.kind = 'reopen_clearance' AND fr.admission_id = NEW.id AND fr.status = 'consumed'
            AND fr.decision = 'approved' AND fr.reopen_seq = NEW.reopen_count) THEN
      RAISE EXCEPTION 'SAP integrity: reopening an admission with a paid payment needs a Finance & Accounts clearance consumed for this reopening' USING ERRCODE = '23000';
    END IF;
"""


def _0060():
    spec = importlib.util.spec_from_file_location("sap_rev_0060", Path(__file__).with_name("0060_sap_phase3_reconciliation.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _new_guard() -> str:
    g = _0060()._new_guard()
    assert g.count(_OLD_COMPLETION) == 1 and g.count(_REOPEN_TAIL) == 1, "0060 sap_admission_guard text changed unexpectedly"
    return g.replace(_OLD_COMPLETION, _NEW_COMPLETION).replace(_REOPEN_TAIL, _REOPEN_TAIL + _FINANCE_CHECK)


def _id():
    return sa.Column("id", UUID, primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _ts(name, nullable=True):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable, server_default=None if nullable else sa.func.now())


def _fk(name, target, nullable=False):
    return sa.Column(name, UUID, sa.ForeignKey(target, ondelete="RESTRICT"), nullable=nullable)


def upgrade() -> None:
    conn = op.get_bind()
    op.create_table(
        "ams_sap_finance_requests", _id(), sa.Column("kind", sa.String(30), nullable=False), _fk("payment_id", "ams_sap_payments.id"),
        _fk("admission_id", "ams_sap_semester_admissions.id", True), _fk("requested_by", "ams_users.id"), _ts("requested_at", False),
        sa.Column("request_remark", sa.Text, nullable=False), sa.Column("bound", JSONB, nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"), sa.Column("decision", sa.String(10)),
        _fk("decided_by", "ams_users.id", True), _ts("decided_at"), sa.Column("decision_remark", sa.Text),
        _ts("consumed_at"), _fk("consumed_by", "ams_users.id", True), sa.Column("consumed_ref", sa.String(100)), sa.Column("reopen_seq", sa.Integer),
        sa.CheckConstraint("kind IN ('reopen_clearance','expiry_confirmation')", name="ck_sap_finreq_kind"),
        sa.CheckConstraint("status IN ('pending','approved','rejected','withdrawn','consumed')", name="ck_sap_finreq_status"),
        sa.CheckConstraint("btrim(request_remark) <> ''", name="ck_sap_finreq_remark"),
        sa.CheckConstraint("kind <> 'reopen_clearance' OR admission_id IS NOT NULL", name="ck_sap_finreq_admission"),
        sa.CheckConstraint("decision IS NULL OR decision IN ('approved','rejected')", name="ck_sap_finreq_decision"),
        sa.CheckConstraint("(decision IS NULL) = (decided_by IS NULL) AND (decision IS NULL) = (decided_at IS NULL)", name="ck_sap_finreq_decided"),
        sa.CheckConstraint("status NOT IN ('approved','consumed') OR decision = 'approved'", name="ck_sap_finreq_approved"),
        sa.CheckConstraint("status <> 'rejected' OR decision = 'rejected'", name="ck_sap_finreq_rejected"),
        sa.CheckConstraint("(status = 'consumed') = (consumed_at IS NOT NULL)", name="ck_sap_finreq_consumed"),
    )
    op.create_index("ix_ams_sap_finance_requests_payment_id", "ams_sap_finance_requests", ["payment_id"])
    op.create_index("ix_ams_sap_finance_requests_admission_id", "ams_sap_finance_requests", ["admission_id"])
    conn.exec_driver_sql("CREATE UNIQUE INDEX uq_sap_finreq_open_clearance ON ams_sap_finance_requests (admission_id) WHERE kind = 'reopen_clearance' AND status IN ('pending','approved')")
    conn.exec_driver_sql("CREATE UNIQUE INDEX uq_sap_finreq_open_expiry ON ams_sap_finance_requests (payment_id) WHERE kind = 'expiry_confirmation' AND status IN ('pending','approved')")
    conn.exec_driver_sql("CREATE UNIQUE INDEX uq_sap_finreq_reopen_seq ON ams_sap_finance_requests (admission_id, reopen_seq) WHERE kind = 'reopen_clearance' AND reopen_seq IS NOT NULL")
    conn.exec_driver_sql(_FINREQ_GUARD)
    conn.exec_driver_sql("CREATE TRIGGER trg_ams_sap_finance_requests_guard BEFORE INSERT OR UPDATE OR DELETE ON ams_sap_finance_requests FOR EACH ROW EXECUTE FUNCTION sap_finreq_guard()")

    op.add_column("ams_sap_payment_status_history", sa.Column("finance_request_id", UUID, sa.ForeignKey("ams_sap_finance_requests.id", ondelete="RESTRICT")))
    conn.exec_driver_sql(_HISTORY_GUARD)
    conn.exec_driver_sql("CREATE TRIGGER trg_ams_sap_payment_status_history_expiry BEFORE INSERT ON ams_sap_payment_status_history FOR EACH ROW EXECUTE FUNCTION sap_history_expiry_guard()")
    conn.exec_driver_sql(_new_guard())


def downgrade() -> None:
    conn = op.get_bind()
    override = os.environ.get("SAP_ALLOW_DESTRUCTIVE_DOWNGRADE") == "1"
    if not override:
        for name, sql, what in (
            ("ams_sap_finance_requests", "SELECT count(*) FROM ams_sap_finance_requests", "Finance request(s)"),
            ("ams_sap_payment_status_history", "SELECT count(*) FROM ams_sap_payment_status_history WHERE finance_request_id IS NOT NULL", "history row(s) that cite a Finance request"),
        ):
            n = conn.exec_driver_sql(sql).scalar()
            if n:
                raise RuntimeError(f"Refusing to downgrade: {name} holds {n} {what} (SAP Phase 4 data). "
                                   "Set SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 only with explicit authorization.")
    conn.exec_driver_sql(_0060()._new_guard())
    conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_ams_sap_payment_status_history_expiry ON ams_sap_payment_status_history")
    conn.exec_driver_sql("DROP FUNCTION IF EXISTS sap_history_expiry_guard()")
    op.drop_column("ams_sap_payment_status_history", "finance_request_id")
    conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_ams_sap_finance_requests_guard ON ams_sap_finance_requests")
    op.drop_table("ams_sap_finance_requests")
    conn.exec_driver_sql("DROP FUNCTION IF EXISTS sap_finreq_guard()")
