"""SAP Phase 2, slice 2: admission windows, eligibility and semester admissions

Revision ID: 0054_sap_windows_admissions
Revises: 0053_sap_academic_foundations
Create Date: 2026-11-20

Admission windows (explicitly opened/closed by a SAP administrator), the administrator's explicit eligibility decisions, and the
semester admission itself. Also adds the deferred foreign key `ams_sap_student_progression.admission_id -> ams_sap_semester_admissions`.

Foreign keys (verified against the current models): ams_colleges, ams_programs, ams_academic_calendars, ams_users (existing) and the
0053 tables ams_sap_batches, ams_sap_programme_terms, ams_sap_student_progression. All RESTRICT.

Downgrade refuses to drop populated tables unless SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1.
"""
import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0054_sap_windows_admissions"
down_revision: Union[str, None] = "0053_sap_academic_foundations"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = ("ams_sap_semester_admissions", "ams_sap_admission_eligibility", "ams_sap_admission_windows")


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
            raise RuntimeError(f"Refusing to downgrade: {t} holds {n} row(s) of SAP admission data. "
                               "Set SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 only with explicit authorization.")


def upgrade() -> None:
    op.create_table(
        "ams_sap_admission_windows", _id(),
        sa.Column("name", sa.String(200), nullable=False),
        _fk("college_id", "ams_colleges.id"), _fk("programme_id", "ams_programs.id"), _fk("calendar_id", "ams_academic_calendars.id"),
        _fk("batch_id", "ams_sap_batches.id"), _fk("target_term_id", "ams_sap_programme_terms.id"),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        _fk("opened_by", "ams_users.id", True), _ts("opened_at", True), _fk("closed_by", "ams_users.id", True), _ts("closed_at", True),
        _fk("created_by", "ams_users.id", True), _ts("created_at"),
        sa.UniqueConstraint("programme_id", "calendar_id", "batch_id", "target_term_id", name="uq_sap_window_scope"),
        sa.CheckConstraint("status IN ('draft','open','closed')", name="ck_sap_window_status"),
    )
    for c in ("college_id", "programme_id", "calendar_id", "batch_id"):
        op.create_index(f"ix_ams_sap_admission_windows_{c}", "ams_sap_admission_windows", [c])

    op.create_table(
        "ams_sap_admission_eligibility", _id(),
        _fk("window_id", "ams_sap_admission_windows.id"), _fk("student_id", "ams_users.id"),
        sa.Column("state", sa.String(20), nullable=False), sa.Column("reason", sa.Text),
        _fk("decided_by", "ams_users.id"), _ts("decided_at"),
        sa.UniqueConstraint("window_id", "student_id", name="uq_sap_eligibility_window_student"),
        sa.CheckConstraint("state IN ('eligible','ineligible')", name="ck_sap_eligibility_state"),
    )
    op.create_index("ix_ams_sap_admission_eligibility_window_id", "ams_sap_admission_eligibility", ["window_id"])
    op.create_index("ix_ams_sap_admission_eligibility_student_id", "ams_sap_admission_eligibility", ["student_id"])

    op.create_table(
        "ams_sap_semester_admissions", _id(),
        _fk("student_id", "ams_users.id"), _fk("window_id", "ams_sap_admission_windows.id"),
        _fk("target_term_id", "ams_sap_programme_terms.id"), _fk("calendar_id", "ams_academic_calendars.id"),
        _fk("from_progression_id", "ams_sap_student_progression.id"), _fk("completed_progression_id", "ams_sap_student_progression.id", True),
        sa.Column("status", sa.String(30), nullable=False, server_default="applied"),
        _ts("applied_at"), _ts("payment_confirmed_at", True),
        _fk("confirmed_by", "ams_users.id", True), _ts("confirmed_at", True),
        _fk("rejected_by", "ams_users.id", True), _ts("rejected_at", True),
        sa.Column("decision_remark", sa.Text), _ts("created_at"), _ts("updated_at"),
        sa.UniqueConstraint("student_id", "window_id", name="uq_sap_admission_student_window"),
        sa.CheckConstraint(
            "status IN ('applied','clearance_approved','awaiting_confirmation','completed','rejected','cancelled','needs_review')",
            name="ck_sap_admission_status"),
    )
    op.create_index("ix_ams_sap_semester_admissions_student_id", "ams_sap_semester_admissions", ["student_id"])
    op.create_index("ix_ams_sap_semester_admissions_window_id", "ams_sap_semester_admissions", ["window_id"])
    op.create_index("uq_sap_admission_active_target", "ams_sap_semester_admissions", ["student_id", "target_term_id", "calendar_id"],
                    unique=True, postgresql_where=sa.text("status <> 'cancelled'"))

    op.create_foreign_key("fk_sap_progression_admission", "ams_sap_student_progression", "ams_sap_semester_admissions",
                          ["admission_id"], ["id"], ondelete="RESTRICT")


def downgrade() -> None:
    _refuse_if_populated(_TABLES)
    op.drop_constraint("fk_sap_progression_admission", "ams_sap_student_progression", type_="foreignkey")
    for t in _TABLES:
        op.drop_table(t)
