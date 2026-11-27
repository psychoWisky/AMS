"""Post-approval revisions (Synopsis / PPW / Advisory Committee) with proceeding PDFs

Revision ID: 0070_revision_requests
Revises: 0069_request_tracking

New tables `ams_revision_requests` (one open revision per target, partial unique index) and
`ams_revision_proceedings` (every uploaded proceeding PDF version). No change to existing tables: a revised Synopsis
is a new `ams_synopses` row with `synopsis_type = 'revise'` (already allowed by `ck_synopsis_type`).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0070_revision_requests"
down_revision: Union[str, None] = "0069_request_tracking"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OPEN = "status IN ('ma_pending','hod_pending','incharge_pending','reverted','editing','resubmitted')"


def upgrade() -> None:
    uid = postgresql.UUID(as_uuid=True)
    user_fk = lambda name: sa.Column(name, uid, sa.ForeignKey("ams_users.id", ondelete="SET NULL"), nullable=True)  # noqa: E731
    op.create_table(
        "ams_revision_requests",
        sa.Column("id", uid, primary_key=True),
        sa.Column("module", sa.String(30), nullable=False),
        sa.Column("target_id", uid, nullable=False),
        sa.Column("new_target_id", uid, nullable=True),
        sa.Column("student_id", uid, sa.ForeignKey("ams_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("revision_number", sa.Integer(), nullable=False),
        user_fk("initiated_by"),
        sa.Column("initiator_role", sa.String(20), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="ma_pending"),
        user_fk("ma_approved_by"), sa.Column("ma_approved_at", sa.DateTime(timezone=True), nullable=True),
        user_fk("hod_approved_by"), sa.Column("hod_approved_at", sa.DateTime(timezone=True), nullable=True),
        user_fk("incharge_approved_by"), sa.Column("incharge_approved_at", sa.DateTime(timezone=True), nullable=True),
        user_fk("reverted_by"), sa.Column("reverted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revert_remark", sa.Text(), nullable=True),
        sa.Column("snapshot", sa.JSON(), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("module IN ('synopsis','ppw','advisory_committee')", name="ck_revision_module"),
    )
    op.create_index("ix_ams_revision_requests_student_id", "ams_revision_requests", ["student_id"])
    op.create_index("uq_revision_one_open", "ams_revision_requests", ["module", "target_id"], unique=True, postgresql_where=sa.text(_OPEN))
    op.create_table(
        "ams_revision_proceedings",
        sa.Column("id", uid, primary_key=True),
        sa.Column("revision_id", uid, sa.ForeignKey("ams_revision_requests.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=False),
        sa.Column("stored_filename", sa.String(100), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        user_fk("uploaded_by"),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("revision_id", "version_number", name="uq_revision_proceeding_version"),
    )
    op.create_index("ix_ams_revision_proceedings_revision_id", "ams_revision_proceedings", ["revision_id"])


def downgrade() -> None:
    op.drop_table("ams_revision_proceedings")
    op.drop_index("uq_revision_one_open", table_name="ams_revision_requests")
    op.drop_index("ix_ams_revision_requests_student_id", table_name="ams_revision_requests")
    op.drop_table("ams_revision_requests")
