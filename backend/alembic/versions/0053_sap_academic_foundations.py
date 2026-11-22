"""SAP Phase 2, slice 1: academic foundations

Revision ID: 0053_sap_academic_foundations
Revises: 0052_sap_security_spine
Create Date: 2026-11-20

Semester Admission and Payment (SAP) — programme-specific semester structures (versioned), programme terms, programme-specific
ORIGINAL admission batches, the student's SAP profile (batch + structure), append-only progression history and two-person batch
corrections. Additive only: no existing table is altered. Triggers that protect these tables arrive in `0058_sap_integrity_triggers`.

Foreign keys (all verified against the current models): ams_programs, ams_academic_calendars, ams_users. Every FK is RESTRICT except
terms -> their structure (CASCADE, but only a DRAFT structure's terms can ever change — see 0058). `ams_sap_student_progression
.admission_id` is created WITHOUT its foreign key here (the admissions table does not exist yet); `0054` adds the FK.

Downgrade refuses to drop populated tables (academic records) unless SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 is set.
"""
import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0053_sap_academic_foundations"
down_revision: Union[str, None] = "0052_sap_security_spine"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = (
    "ams_sap_batch_corrections", "ams_sap_student_progression", "ams_sap_student_profiles",
    "ams_sap_batches", "ams_sap_programme_terms", "ams_sap_programme_structures",
)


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
            raise RuntimeError(f"Refusing to downgrade: {t} holds {n} row(s) of SAP academic data. "
                               "Set SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 only with explicit authorization.")


def upgrade() -> None:
    op.create_table(
        "ams_sap_programme_structures", _id(),
        _fk("programme_id", "ams_programs.id"),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        _fk("created_by", "ams_users.id", True), _ts("created_at"), _ts("activated_at", True),
        sa.UniqueConstraint("programme_id", "name", "version", name="uq_sap_structure_version"),
        sa.CheckConstraint("status IN ('draft','active','retired')", name="ck_sap_structure_status"),
    )
    op.create_index("ix_ams_sap_programme_structures_programme_id", "ams_sap_programme_structures", ["programme_id"])
    op.create_index("uq_sap_structure_one_active", "ams_sap_programme_structures", ["programme_id", "name"], unique=True, postgresql_where=sa.text("status = 'active'"))

    op.create_table(
        "ams_sap_programme_terms", _id(),
        sa.Column("structure_id", UUID, sa.ForeignKey("ams_sap_programme_structures.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sequence_no", sa.Integer, nullable=False), sa.Column("year_no", sa.Integer, nullable=False),
        sa.Column("term_in_year", sa.Integer, nullable=False), sa.Column("label", sa.String(100), nullable=False),
        sa.Column("duration_months", sa.Integer), sa.Column("is_final", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.UniqueConstraint("structure_id", "sequence_no", name="uq_sap_term_sequence"),
        sa.UniqueConstraint("structure_id", "year_no", "term_in_year", name="uq_sap_term_year_slot"),
        sa.CheckConstraint("sequence_no >= 1 AND year_no >= 1 AND term_in_year >= 1", name="ck_sap_term_positive"),
        sa.CheckConstraint("duration_months IS NULL OR duration_months > 0", name="ck_sap_term_duration"),
    )
    op.create_index("ix_ams_sap_programme_terms_structure_id", "ams_sap_programme_terms", ["structure_id"])
    op.create_index("uq_sap_term_one_final", "ams_sap_programme_terms", ["structure_id"], unique=True, postgresql_where=sa.text("is_final"))

    op.create_table(
        "ams_sap_batches", _id(),
        _fk("programme_id", "ams_programs.id"), _fk("admission_calendar_id", "ams_academic_calendars.id"),
        sa.Column("name", sa.String(120), nullable=False), sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        _fk("created_by", "ams_users.id", True), _ts("created_at"),
        sa.UniqueConstraint("programme_id", "admission_calendar_id", name="uq_sap_batch_programme_calendar"),
        sa.UniqueConstraint("programme_id", "name", name="uq_sap_batch_programme_name"),
        sa.CheckConstraint("status IN ('active','closed')", name="ck_sap_batch_status"),
    )
    op.create_index("ix_ams_sap_batches_programme_id", "ams_sap_batches", ["programme_id"])
    op.create_index("ix_ams_sap_batches_admission_calendar_id", "ams_sap_batches", ["admission_calendar_id"])

    op.create_table(
        "ams_sap_student_profiles",
        sa.Column("student_id", UUID, sa.ForeignKey("ams_users.id", ondelete="RESTRICT"), primary_key=True),
        _fk("programme_id", "ams_programs.id"), _fk("batch_id", "ams_sap_batches.id"), _fk("structure_id", "ams_sap_programme_structures.id"),
        _fk("created_by", "ams_users.id", True), _ts("created_at"),
    )
    for c in ("programme_id", "batch_id", "structure_id"):
        op.create_index(f"ix_ams_sap_student_profiles_{c}", "ams_sap_student_profiles", [c])

    op.create_table(
        "ams_sap_student_progression", _id(),
        _fk("student_id", "ams_users.id"), _fk("term_id", "ams_sap_programme_terms.id"),
        sa.Column("state", sa.String(30), nullable=False, server_default="active"),
        sa.Column("is_current", sa.Boolean, nullable=False, server_default=sa.true()),
        _ts("effective_from"), _ts("effective_to", True),
        sa.Column("cause", sa.String(30), nullable=False),
        sa.Column("admission_id", UUID, nullable=True),      # FK added by 0054 (admissions table does not exist yet)
        _fk("changed_by", "ams_users.id", True), sa.Column("reason", sa.Text), _ts("created_at"),
        sa.CheckConstraint("state IN ('active','programme_completed')", name="ck_sap_progression_state"),
        sa.CheckConstraint("cause IN ('import','admin_assign','admission','manual_promote','manual_demote','correction')", name="ck_sap_progression_cause"),
        sa.CheckConstraint("is_current = (effective_to IS NULL)", name="ck_sap_progression_current"),
    )
    op.create_index("ix_ams_sap_student_progression_student_id", "ams_sap_student_progression", ["student_id"])
    op.create_index("uq_sap_progression_one_current", "ams_sap_student_progression", ["student_id"], unique=True, postgresql_where=sa.text("is_current"))

    op.create_table(
        "ams_sap_batch_corrections", _id(),
        _fk("student_id", "ams_users.id"), _fk("from_batch_id", "ams_sap_batches.id"), _fk("to_batch_id", "ams_sap_batches.id"),
        sa.Column("reason", sa.Text, nullable=False), sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        _fk("requested_by", "ams_users.id"), _ts("requested_at"), _fk("decided_by", "ams_users.id", True), _ts("decided_at", True),
        sa.Column("decision_remark", sa.Text),
        sa.CheckConstraint("status IN ('pending','approved','rejected')", name="ck_sap_batch_correction_status"),
        sa.CheckConstraint("from_batch_id <> to_batch_id", name="ck_sap_batch_correction_differs"),
        sa.CheckConstraint("btrim(reason) <> ''", name="ck_sap_batch_correction_reason"),
        sa.CheckConstraint("decided_by IS NULL OR decided_by <> requested_by", name="ck_sap_batch_correction_two_person"),
    )
    op.create_index("ix_ams_sap_batch_corrections_student_id", "ams_sap_batch_corrections", ["student_id"])
    op.create_index("uq_sap_batch_correction_one_pending", "ams_sap_batch_corrections", ["student_id"], unique=True, postgresql_where=sa.text("status = 'pending'"))


def downgrade() -> None:
    _refuse_if_populated(_TABLES)
    for t in _TABLES:
        op.drop_table(t)
