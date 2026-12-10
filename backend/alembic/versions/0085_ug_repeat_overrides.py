"""UG whole-year repeat limits: Super Admin overrides (additive allowance; the repeat count itself is never stored - it is derived from the approved gradesheets)

Revision ID: 0085_ug_repeat_overrides
Revises: 0084_ug_moderation
Create Date: 2026-12-10
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0085_ug_repeat_overrides"
down_revision: Union[str, None] = "0084_ug_moderation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ams_ug_repeat_overrides",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("student_id", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("scope", sa.String(10), nullable=False), sa.Column("professional_year", sa.Integer),
        sa.Column("additional_repeats", sa.Integer, nullable=False, server_default="1"), sa.Column("reason", sa.Text, nullable=False),
        sa.Column("authorised_by", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("authorised_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("revoked_by", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="RESTRICT")),
        sa.Column("revoked_at", sa.DateTime(timezone=True)), sa.Column("revoke_reason", sa.Text),
        sa.CheckConstraint("(scope = 'year' AND professional_year BETWEEN 1 AND 4) OR (scope = 'lifecycle' AND professional_year IS NULL)", name="ck_ug_repeat_override_scope"),
        sa.CheckConstraint("additional_repeats > 0", name="ck_ug_repeat_override_positive"),
        sa.CheckConstraint("length(btrim(reason)) >= 10", name="ck_ug_repeat_override_reason"),
    )
    op.create_index("ix_ams_ug_repeat_overrides_student_id", "ams_ug_repeat_overrides", ["student_id"])


def downgrade() -> None:
    op.drop_table("ams_ug_repeat_overrides")
