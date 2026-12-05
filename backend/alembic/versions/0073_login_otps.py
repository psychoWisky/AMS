"""Login OTP challenges (two-factor sign-in: password, then an emailed code)

Revision ID: 0073_login_otps
Revises: 0072_multiple_new_gradesheets

Adds `ams_login_otps` — one row per password-verified sign-in awaiting its code. Only a SHA-256 of the code is stored. No existing row is touched.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0073_login_otps"
down_revision: Union[str, None] = "0072_multiple_new_gradesheets"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ams_login_otps",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("scope", sa.String(10), nullable=False),
        sa.Column("portal", sa.String(20), nullable=True),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("used", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_ams_login_otps_user_id", "ams_login_otps", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_ams_login_otps_user_id", table_name="ams_login_otps")
    op.drop_table("ams_login_otps")
