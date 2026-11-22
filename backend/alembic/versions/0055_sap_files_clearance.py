"""SAP Phase 2, slice 3: shared SAP files and the clearance workflow

Revision ID: 0055_sap_files_clearance
Revises: 0054_sap_windows_admissions
Create Date: 2026-11-20

Shared file metadata (`ams_sap_files`, immutable), AVFU's prescribed clearance form as a versioned FILE template, one clearance case
per admission, immutable versioned submissions and an append-only review history (approve / return / reopen).

Foreign keys (verified against the current models): ams_users (existing); ams_sap_admission_windows and ams_sap_semester_admissions
(0054). All RESTRICT. The AVFU form's fields are deliberately NOT modelled.

Downgrade refuses to drop populated tables unless SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1.
"""
import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0055_sap_files_clearance"
down_revision: Union[str, None] = "0054_sap_windows_admissions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = ("ams_sap_clearance_reviews", "ams_sap_clearance_submissions", "ams_sap_clearance_cases",
           "ams_sap_clearance_form_templates", "ams_sap_files")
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
            raise RuntimeError(f"Refusing to downgrade: {t} holds {n} row(s) of SAP clearance/file data. "
                               "Set SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 only with explicit authorization.")


def upgrade() -> None:
    op.create_table(
        "ams_sap_files", _id(),
        _fk("owner_student_id", "ams_users.id", True), sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=False), sa.Column("stored_filename", sa.String(100), nullable=False),
        sa.Column("content_type", sa.String(100), nullable=False), sa.Column("size_bytes", sa.Integer, nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False), _fk("uploaded_by", "ams_users.id"), _ts("uploaded_at"),
        sa.CheckConstraint("kind IN ('clearance_template','clearance_submission','payment_evidence')", name="ck_sap_file_kind"),
        sa.CheckConstraint("(kind = 'clearance_template') = (owner_student_id IS NULL)", name="ck_sap_file_owner"),
    )
    op.create_index("ix_ams_sap_files_owner_student_id", "ams_sap_files", ["owner_student_id"])

    op.create_table(
        "ams_sap_clearance_form_templates", _id(),
        _fk("window_id", "ams_sap_admission_windows.id", True), sa.Column("version", sa.Integer, nullable=False),
        _fk("file_id", "ams_sap_files.id"), sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("note", sa.Text), _fk("published_by", "ams_users.id"), _ts("published_at"),
    )
    op.create_index("ix_ams_sap_clearance_form_templates_window_id", "ams_sap_clearance_form_templates", ["window_id"])
    op.execute(f"CREATE UNIQUE INDEX uq_sap_template_scope_version ON ams_sap_clearance_form_templates (COALESCE(window_id, {_ZERO}), version)")
    op.execute(f"CREATE UNIQUE INDEX uq_sap_template_one_active ON ams_sap_clearance_form_templates (COALESCE(window_id, {_ZERO})) WHERE is_active")

    op.create_table(
        "ams_sap_clearance_cases", _id(),
        _fk("admission_id", "ams_sap_semester_admissions.id"), _fk("template_id", "ams_sap_clearance_form_templates.id", True),
        sa.Column("status", sa.String(30), nullable=False, server_default="not_submitted"), _ts("created_at"), _ts("updated_at"),
        sa.UniqueConstraint("admission_id", name="uq_sap_clearance_case_admission"),
        sa.CheckConstraint("status IN ('not_submitted','submitted','resubmitted','returned_for_correction','approved')", name="ck_sap_clearance_status"),
    )

    op.create_table(
        "ams_sap_clearance_submissions", _id(),
        _fk("case_id", "ams_sap_clearance_cases.id"), sa.Column("version_no", sa.Integer, nullable=False),
        _fk("file_id", "ams_sap_files.id"), sa.Column("student_note", sa.Text), _fk("submitted_by", "ams_users.id"), _ts("submitted_at"),
        sa.UniqueConstraint("case_id", "version_no", name="uq_sap_clearance_version"),
        sa.UniqueConstraint("file_id", name="uq_sap_clearance_file"),
    )
    op.create_index("ix_ams_sap_clearance_submissions_case_id", "ams_sap_clearance_submissions", ["case_id"])

    op.create_table(
        "ams_sap_clearance_reviews", _id(),
        sa.Column("seq", sa.BigInteger, sa.Identity(), nullable=False, unique=True),
        _fk("submission_id", "ams_sap_clearance_submissions.id"), sa.Column("decision", sa.String(20), nullable=False),
        sa.Column("remark", sa.Text), _fk("reviewed_by", "ams_users.id"), _ts("reviewed_at"),
        sa.CheckConstraint("decision IN ('approved','returned','reopened')", name="ck_sap_clearance_review_decision"),
        sa.CheckConstraint("decision = 'approved' OR (remark IS NOT NULL AND btrim(remark) <> '')", name="ck_sap_clearance_review_remark"),
    )
    op.create_index("ix_ams_sap_clearance_reviews_submission_id", "ams_sap_clearance_reviews", ["submission_id"])
    op.create_index("uq_sap_clearance_one_initial_decision", "ams_sap_clearance_reviews", ["submission_id"], unique=True,
                    postgresql_where=sa.text("decision IN ('approved','returned')"))
    op.create_index("uq_sap_clearance_one_reopen", "ams_sap_clearance_reviews", ["submission_id"], unique=True,
                    postgresql_where=sa.text("decision = 'reopened'"))


def downgrade() -> None:
    _refuse_if_populated(_TABLES)
    for t in _TABLES:
        op.drop_table(t)
