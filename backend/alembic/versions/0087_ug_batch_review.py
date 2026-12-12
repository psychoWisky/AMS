"""UG batch review: the Incharge Academic Cell (UG) decides whether a compiled batch goes to moderation

Revision ID: 0087_ug_batch_review
Revises: 0086_ug_noncredit_ncc_internship
Create Date: 2026-12-13

One new table, `ams_ug_batch_reviews` (one row per academic year x UG programme x professional year). No row = the batch is still with the CoE. Nothing existing is
changed or backfilled: batches already published or moderated keep their current behaviour (the publication gate still admits their republication). Downgrade drops the table.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0087_ug_batch_review"
down_revision: Union[str, None] = "0086_ug_noncredit_ncc_internship"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ams_ug_batch_reviews",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("calendar_id", UUID(as_uuid=True), sa.ForeignKey("ams_academic_calendars.id", ondelete="CASCADE"), nullable=False),
        sa.Column("program_id", UUID(as_uuid=True), sa.ForeignKey("ams_programs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("professional_year", sa.Integer, nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("updated_by", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("calendar_id", "program_id", "professional_year", name="uq_ug_batch_review_batch"),
        sa.CheckConstraint("professional_year BETWEEN 1 AND 4", name="ck_ug_batch_review_year"),
        sa.CheckConstraint("state IN ('with_incharge','in_moderation','cleared','recall_requested')", name="ck_ug_batch_review_state"),
    )


def downgrade() -> None:
    op.drop_table("ams_ug_batch_reviews")
