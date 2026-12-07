"""Research credits (BUSINESS_LOGIC.md BH): the programme's required total, and the credits a student chose for one enrollment.

Revision ID: 0079_research_credits
Revises: 0078_student_withdrawal
"""
from alembic import op
import sqlalchemy as sa

revision = "0079_research_credits"
down_revision = "0078_student_withdrawal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ams_programs", sa.Column("research_credits", sa.Integer(), nullable=True))
    op.add_column("ams_student_enrollments", sa.Column("credits", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("ams_student_enrollments", "credits")
    op.drop_column("ams_programs", "research_credits")
