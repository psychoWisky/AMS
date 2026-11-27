"""Faculty membership requests (cross-college add/remove) + designation display order

Revision ID: 0068_faculty_membership_order
Revises: 0067_faculty_deletion_requests

* New table `ams_faculty_membership_requests` (BUSINESS_LOGIC.md AP): HOD asks to add an existing faculty member from
  another College/Outstation to their department (or remove them again); Super Admin approves/rejects.
* `ams_designations.sort_order` (nullable INTEGER) for designation-wise faculty lists; the three seeded designations
  get 1/2/3 (Professor, Associate Professor, Assistant Professor), everything else stays NULL (= listed last).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0068_faculty_membership_order"
down_revision: Union[str, None] = "0067_faculty_deletion_requests"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("ams_designations", sa.Column("sort_order", sa.Integer(), nullable=True))
    op.execute("""
        UPDATE ams_designations SET sort_order = CASE lower(name)
            WHEN 'professor' THEN 1 WHEN 'associate professor' THEN 2 WHEN 'assistant professor' THEN 3 END
        WHERE lower(name) IN ('professor', 'associate professor', 'assistant professor')
    """)
    uid = postgresql.UUID(as_uuid=True)
    op.create_table(
        "ams_faculty_membership_requests",
        sa.Column("id", uid, primary_key=True),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("faculty_id", uid, sa.ForeignKey("ams_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("department_id", uid, sa.ForeignKey("ams_departments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("requested_by", uid, sa.ForeignKey("ams_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("remark", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("decision_remark", sa.Text(), nullable=True),
        sa.Column("decided_by", uid, sa.ForeignKey("ams_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("kind IN ('add', 'remove')", name="ck_faculty_membership_kind"),
    )
    op.create_index("ix_ams_faculty_membership_requests_faculty_id", "ams_faculty_membership_requests", ["faculty_id"])
    op.create_index("uq_faculty_membership_one_pending", "ams_faculty_membership_requests", ["faculty_id", "department_id"],
                    unique=True, postgresql_where=sa.text("status = 'pending'"))


def downgrade() -> None:
    op.drop_index("uq_faculty_membership_one_pending", table_name="ams_faculty_membership_requests")
    op.drop_index("ix_ams_faculty_membership_requests_faculty_id", table_name="ams_faculty_membership_requests")
    op.drop_table("ams_faculty_membership_requests")
    op.drop_column("ams_designations", "sort_order")
