"""External Examiner evaluation forms (report, marks, bill, marked-up thesis) and the Incharge's final thesis marks

Revision ID: 0077_thesis_examiner_forms
Revises: 0076_ug_workflow

Only adds nullable columns; no existing row is touched.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0077_thesis_examiner_forms"
down_revision: Union[str, None] = "0076_ug_workflow"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_EVAL = "ams_thesis_external_evaluations"


def _eval_columns():
    return [
        sa.Column("report_form", postgresql.JSONB),
        sa.Column("marks", sa.Numeric(5, 2)),
        sa.Column("bill", postgresql.JSONB),
        sa.Column("entered_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="SET NULL")),
        sa.Column("thesis_stored_filename", sa.String(100)),
        sa.Column("thesis_original_filename", sa.String(255)),
    ]


def _thesis_columns():
    return [
        sa.Column("final_marks", sa.Numeric(5, 2)),
        sa.Column("final_marks_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="SET NULL")),
        sa.Column("final_marks_at", sa.DateTime(timezone=True)),
    ]


def upgrade() -> None:
    for column in _eval_columns():
        op.add_column(_EVAL, column)
    for column in _thesis_columns():
        op.add_column("ams_theses", column)


def downgrade() -> None:
    for column in _thesis_columns():
        op.drop_column("ams_theses", column.name)
    for column in _eval_columns():
        op.drop_column(_EVAL, column.name)
