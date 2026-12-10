"""UG moderation committees, members and proposals; the grace actually applied on each professional-year result line

Revision ID: 0084_ug_moderation
Revises: 0083_ug_roles
Create Date: 2026-12-10

Additive only: three new tables and three nullable columns on ams_ug_year_result_courses. Original marks (ams_grade_entry_marks) and course outcomes
(ams_ug_entry_outcomes) are never touched - grace is applied at compilation from the approved proposal.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0084_ug_moderation"
down_revision: Union[str, None] = "0083_ug_roles"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _u(name, target=None, nullable=True, ondelete="RESTRICT"):
    return sa.Column(name, UUID(as_uuid=True), sa.ForeignKey(target, ondelete=ondelete) if target else None, nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "ams_ug_moderation_committees",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        _u("calendar_id", "ams_academic_calendars.id", False), _u("program_id", "ams_programs.id", False),
        sa.Column("professional_year", sa.Integer, nullable=False), _u("dean_id", "ams_users.id"),
        sa.Column("grace_limit", sa.Numeric(5, 2), nullable=False), sa.Column("status", sa.String(20), nullable=False, server_default="open"),
        sa.Column("moderated_at", sa.DateTime(timezone=True)), _u("created_by", "ams_users.id"), sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("calendar_id", "program_id", "professional_year", name="uq_ug_moderation_committee_batch"),
        sa.CheckConstraint("professional_year BETWEEN 1 AND 4", name="ck_ug_moderation_committee_year"),
        sa.CheckConstraint("status IN ('open','moderated')", name="ck_ug_moderation_committee_status"),
        sa.CheckConstraint("grace_limit >= 0", name="ck_ug_moderation_committee_limit"),
    )
    op.create_table(
        "ams_ug_moderation_members",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        _u("committee_id", "ams_ug_moderation_committees.id", False, "CASCADE"), _u("faculty_id", "ams_users.id", False),
        sa.Column("seat", sa.Integer, nullable=False), _u("appointed_by", "ams_users.id"), sa.Column("appointed_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        _u("removed_by", "ams_users.id"), sa.Column("removed_at", sa.DateTime(timezone=True)), sa.Column("removed_reason", sa.Text),
        sa.CheckConstraint("seat IN (1, 2)", name="ck_ug_moderation_member_seat"),
    )
    op.create_index("ix_ams_ug_moderation_members_committee_id", "ams_ug_moderation_members", ["committee_id"])
    op.create_index("uq_ug_moderation_member_seat", "ams_ug_moderation_members", ["committee_id", "seat"], unique=True, postgresql_where=sa.text("removed_at IS NULL"))
    op.create_index("uq_ug_moderation_member_person", "ams_ug_moderation_members", ["committee_id", "faculty_id"], unique=True, postgresql_where=sa.text("removed_at IS NULL"))
    op.create_table(
        "ams_ug_moderation_proposals",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        _u("committee_id", "ams_ug_moderation_committees.id", False, "CASCADE"), sa.Column("number", sa.Integer, nullable=False),
        sa.Column("no_grace", sa.Boolean, nullable=False, server_default="false"), _u("offering_id", "ams_course_offerings.id"),
        sa.Column("component", sa.String(10)), sa.Column("marks", sa.Numeric(5, 2), nullable=False, server_default="0"),
        sa.Column("status", sa.String(20), nullable=False), _u("proposed_by", "ams_users.id", False), sa.Column("proposed_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("remark", sa.Text), _u("reviewed_by", "ams_users.id"), sa.Column("reviewed_at", sa.DateTime(timezone=True)), sa.Column("review_remark", sa.Text),
        _u("dean_by", "ams_users.id"), sa.Column("dean_at", sa.DateTime(timezone=True)), sa.Column("dean_remark", sa.Text),
        _u("closed_by", "ams_users.id"), sa.Column("closed_at", sa.DateTime(timezone=True)), _u("supersedes_id", "ams_ug_moderation_proposals.id"),
        sa.UniqueConstraint("committee_id", "number", name="uq_ug_moderation_proposal_number"),
        sa.CheckConstraint("status IN ('pending_review','pending_dean','approved','rejected','withdrawn','superseded')", name="ck_ug_moderation_proposal_status"),
        sa.CheckConstraint("(no_grace AND offering_id IS NULL AND component IS NULL AND marks = 0 AND remark IS NOT NULL AND length(btrim(remark)) > 0) OR "
                           "(NOT no_grace AND offering_id IS NOT NULL AND component IN ('theory','practical') AND marks > 0)", name="ck_ug_moderation_proposal_shape"),
        sa.CheckConstraint("reviewed_by IS NULL OR reviewed_by <> proposed_by", name="ck_ug_moderation_proposal_reviewer"),
    )
    op.create_index("ix_ams_ug_moderation_proposals_committee_id", "ams_ug_moderation_proposals", ["committee_id"])
    op.create_index("uq_ug_moderation_proposal_in_flight", "ams_ug_moderation_proposals", ["committee_id"], unique=True,
                    postgresql_where=sa.text("status IN ('pending_review','pending_dean')"))
    op.create_index("uq_ug_moderation_proposal_approved", "ams_ug_moderation_proposals", ["committee_id"], unique=True, postgresql_where=sa.text("status = 'approved'"))
    op.add_column("ams_ug_year_result_courses", sa.Column("grace_theory", sa.Numeric(5, 2), nullable=True))
    op.add_column("ams_ug_year_result_courses", sa.Column("grace_practical", sa.Numeric(5, 2), nullable=True))
    op.add_column("ams_ug_year_result_courses", _u("moderation_proposal_id", "ams_ug_moderation_proposals.id"))


def downgrade() -> None:
    op.drop_column("ams_ug_year_result_courses", "moderation_proposal_id")
    op.drop_column("ams_ug_year_result_courses", "grace_practical")
    op.drop_column("ams_ug_year_result_courses", "grace_theory")
    op.drop_table("ams_ug_moderation_proposals")
    op.drop_table("ams_ug_moderation_members")
    op.drop_table("ams_ug_moderation_committees")
