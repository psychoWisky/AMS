"""Thesis external evaluation: appointment number (typed in by the Incharge Academic Cell, printed on the remuneration bill).

Revision ID: 0082_eval_appointment_no
Revises: 0081_comp_exam_receipt
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0082_eval_appointment_no"
down_revision: Union[str, None] = "0081_comp_exam_receipt"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("ams_thesis_external_evaluations", sa.Column("appointment_no", sa.String(100), nullable=True))


def downgrade() -> None:
    op.drop_column("ams_thesis_external_evaluations", "appointment_no")
