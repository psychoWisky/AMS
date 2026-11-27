"""Faculty deletion requests (HOD -> Super Admin)

Revision ID: 0067_faculty_deletion_requests
Revises: 0066_synopsis_thesis_revision

New table `ams_faculty_deletion_requests` (BUSINESS_LOGIC.md AO). No change to existing tables: Super Admin
deactivate/reactivate reuses `ams_users.is_active`, and the hard delete removes the user's own rows
(sessions, role assignments, notifications) and is refused whenever any other table references the account.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0067_faculty_deletion_requests"
down_revision: Union[str, None] = "0066_synopsis_thesis_revision"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    uid = postgresql.UUID(as_uuid=True)
    op.create_table(
        "ams_faculty_deletion_requests",
        sa.Column("id", uid, primary_key=True),
        sa.Column("faculty_id", uid, sa.ForeignKey("ams_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("faculty_name_snapshot", sa.Text(), nullable=False),
        sa.Column("faculty_email_snapshot", sa.Text(), nullable=False),
        sa.Column("department_id", uid, sa.ForeignKey("ams_departments.id", ondelete="SET NULL"), nullable=True),
        sa.Column("requested_by", uid, sa.ForeignKey("ams_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("decision", sa.String(20), nullable=True),
        sa.Column("decision_remark", sa.Text(), nullable=True),
        sa.Column("decided_by", uid, sa.ForeignKey("ams_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_ams_faculty_deletion_requests_faculty_id", "ams_faculty_deletion_requests", ["faculty_id"])
    op.create_index("uq_faculty_deletion_one_pending", "ams_faculty_deletion_requests", ["faculty_id"], unique=True,
                    postgresql_where=sa.text("status = 'pending'"))


def downgrade() -> None:
    op.drop_index("uq_faculty_deletion_one_pending", table_name="ams_faculty_deletion_requests")
    op.drop_index("ix_ams_faculty_deletion_requests_faculty_id", table_name="ams_faculty_deletion_requests")
    op.drop_table("ams_faculty_deletion_requests")
