"""Comprehensive Exam: payment receipt on the application.

Revision ID: 0081_comp_exam_receipt
Revises: 0080_ug_academic_rules
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0081_comp_exam_receipt"
down_revision: Union[str, None] = "0080_ug_academic_rules"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_T = "ams_comprehensive_exam_applications"


def upgrade() -> None:
    op.add_column(_T, sa.Column("receipt_stored_filename", sa.String(100), nullable=True))
    op.add_column(_T, sa.Column("receipt_original_filename", sa.String(255), nullable=True))
    op.add_column(_T, sa.Column("receipt_content_type", sa.String(100), nullable=True))


def downgrade() -> None:
    for c in ("receipt_content_type", "receipt_original_filename", "receipt_stored_filename"):
        op.drop_column(_T, c)
