"""Student withdrawal (BUSINESS_LOGIC.md BG): three columns on the user row.

Revision ID: 0078_student_withdrawal
Revises: 0077_thesis_examiner_forms
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0078_student_withdrawal"
down_revision = "0077_thesis_examiner_forms"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0071 inserts a user; in the same transaction its deferred triggers must fire before ams_users can be altered.
    op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    op.add_column("ams_users", sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("ams_users", sa.Column("withdrawn_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="SET NULL"), nullable=True))
    op.add_column("ams_users", sa.Column("withdrawal_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    for column in ("withdrawal_reason", "withdrawn_by", "withdrawn_at"):
        op.drop_column("ams_users", column)
