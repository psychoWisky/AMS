"""SAP Phase 2, slice 4: fee components, versioned fee structures and immutable fee obligations

Revision ID: 0056_sap_fee_obligations
Revises: 0055_sap_files_clearance
Create Date: 2026-11-20

Fee components, versioned fee structures with their lines, and the per-admission fee OBLIGATION with an immutable snapshot of its
lines. Money is NUMERIC(12,2). Full payment only: there are deliberately no partial-payment, instalment or balance columns.
Adjustments, concessions, scholarships, fines and arrears are NOT part of this revision (institutional policy is pending).

Foreign keys (verified against the current models): ams_programs, ams_academic_calendars, ams_users (existing); ams_sap_programme_terms,
ams_sap_batches (0053); ams_sap_semester_admissions (0054). All RESTRICT (structure lines CASCADE from a DRAFT structure only).

Downgrade refuses to drop populated tables unless SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1.
"""
import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0056_sap_fee_obligations"
down_revision: Union[str, None] = "0055_sap_files_clearance"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = ("ams_sap_fee_obligation_lines", "ams_sap_fee_obligations", "ams_sap_fee_structure_lines",
           "ams_sap_fee_structures", "ams_sap_fee_components")
_ZERO = "'00000000-0000-0000-0000-000000000000'::uuid"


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
            raise RuntimeError(f"Refusing to downgrade: {t} holds {n} row(s) of SAP fee data. "
                               "Set SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 only with explicit authorization.")


def upgrade() -> None:
    op.create_table(
        "ams_sap_fee_components", _id(),
        sa.Column("code", sa.String(40), nullable=False, unique=True), sa.Column("name", sa.String(200), nullable=False),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true()), _fk("created_by", "ams_users.id", True), _ts("created_at"),
    )

    op.create_table(
        "ams_sap_fee_structures", _id(),
        _fk("programme_id", "ams_programs.id"), _fk("calendar_id", "ams_academic_calendars.id"), _fk("term_id", "ams_sap_programme_terms.id"),
        _fk("batch_id", "ams_sap_batches.id", True), sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"), sa.Column("currency", sa.String(3), nullable=False, server_default="INR"),
        sa.Column("effective_from", sa.Date), sa.Column("effective_to", sa.Date),
        _fk("created_by", "ams_users.id", True), _ts("created_at"), _ts("activated_at", True),
        sa.CheckConstraint("status IN ('draft','active','retired')", name="ck_sap_fee_structure_status"),
        sa.CheckConstraint("currency = 'INR'", name="ck_sap_fee_structure_currency"),
        sa.CheckConstraint("effective_to IS NULL OR effective_from IS NULL OR effective_to >= effective_from", name="ck_sap_fee_structure_dates"),
    )
    for c in ("programme_id", "calendar_id", "term_id"):
        op.create_index(f"ix_ams_sap_fee_structures_{c}", "ams_sap_fee_structures", [c])
    op.execute(f"CREATE UNIQUE INDEX uq_sap_fee_structure_version ON ams_sap_fee_structures (programme_id, calendar_id, term_id, COALESCE(batch_id, {_ZERO}), version)")
    op.execute(f"CREATE UNIQUE INDEX uq_sap_fee_structure_one_active ON ams_sap_fee_structures (programme_id, calendar_id, term_id, COALESCE(batch_id, {_ZERO})) WHERE status = 'active'")

    op.create_table(
        "ams_sap_fee_structure_lines", _id(),
        sa.Column("structure_id", UUID, sa.ForeignKey("ams_sap_fee_structures.id", ondelete="CASCADE"), nullable=False),
        _fk("component_id", "ams_sap_fee_components.id"), sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("sort_order", sa.Integer, nullable=False, server_default="0"),
        sa.UniqueConstraint("structure_id", "component_id", name="uq_sap_fee_line_component"),
        sa.CheckConstraint("amount >= 0", name="ck_sap_fee_line_amount"),
    )
    op.create_index("ix_ams_sap_fee_structure_lines_structure_id", "ams_sap_fee_structure_lines", ["structure_id"])

    op.create_table(
        "ams_sap_fee_obligations", _id(),
        _fk("student_id", "ams_users.id"), _fk("admission_id", "ams_sap_semester_admissions.id"), _fk("structure_id", "ams_sap_fee_structures.id"),
        sa.Column("currency", sa.String(3), nullable=False, server_default="INR"), sa.Column("total_amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="issued"), _ts("paid_at", True), _ts("created_at"),
        sa.CheckConstraint("status IN ('issued','paid','cancelled')", name="ck_sap_obligation_status"),
        sa.CheckConstraint("currency = 'INR'", name="ck_sap_obligation_currency"),
        sa.CheckConstraint("total_amount > 0", name="ck_sap_obligation_total"),
    )
    op.create_index("ix_ams_sap_fee_obligations_student_id", "ams_sap_fee_obligations", ["student_id"])
    op.create_index("ix_ams_sap_fee_obligations_admission_id", "ams_sap_fee_obligations", ["admission_id"])
    op.create_index("uq_sap_obligation_one_per_admission", "ams_sap_fee_obligations", ["admission_id"], unique=True, postgresql_where=sa.text("status <> 'cancelled'"))

    op.create_table(
        "ams_sap_fee_obligation_lines", _id(),
        _fk("obligation_id", "ams_sap_fee_obligations.id"), sa.Column("component_code", sa.String(40), nullable=False),
        sa.Column("component_name", sa.String(200), nullable=False), sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("sort_order", sa.Integer, nullable=False, server_default="0"),
        sa.CheckConstraint("amount >= 0", name="ck_sap_obligation_line_amount"),
    )
    op.create_index("ix_ams_sap_fee_obligation_lines_obligation_id", "ams_sap_fee_obligation_lines", ["obligation_id"])


def downgrade() -> None:
    _refuse_if_populated(_TABLES)
    for t in _TABLES:
        op.drop_table(t)
