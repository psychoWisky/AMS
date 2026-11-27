"""Request & approval tracking: event log + per-user "opened" records

Revision ID: 0069_request_tracking
Revises: 0068_faculty_membership_order

* `ams_request_events` — append-only approval audit log for workflows that keep only their current state
  (Advisory Committee, Course Registration). Other workflows' history is read from their own tables.
* `ams_request_views` — first time a user opened a request in the Request Tracker (New vs Pending).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0069_request_tracking"
down_revision: Union[str, None] = "0068_faculty_membership_order"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    uid = postgresql.UUID(as_uuid=True)
    op.create_table(
        "ams_request_events",
        sa.Column("id", uid, primary_key=True),
        sa.Column("module", sa.String(40), nullable=False),
        sa.Column("request_id", sa.String(64), nullable=False),
        sa.Column("action", sa.String(30), nullable=False),
        sa.Column("stage_label", sa.String(120), nullable=True),
        sa.Column("actor_id", uid, sa.ForeignKey("ams_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("actor_role", sa.String(60), nullable=True),
        sa.Column("remark", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_request_events_request", "ams_request_events", ["module", "request_id"])
    op.create_table(
        "ams_request_views",
        sa.Column("id", uid, primary_key=True),
        sa.Column("user_id", uid, sa.ForeignKey("ams_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("module", sa.String(40), nullable=False),
        sa.Column("request_id", sa.String(64), nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "module", "request_id", name="uq_request_view"),
    )


def downgrade() -> None:
    op.drop_table("ams_request_views")
    op.drop_index("ix_request_events_request", table_name="ams_request_events")
    op.drop_table("ams_request_events")
