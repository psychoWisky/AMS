"""Published result versions (AMS-SAP academic progression integration)

Revision ID: 0074_result_versions
Revises: 0073_login_otps

`ams_student_semester_results` keeps only the CURRENT compile of a student's semester: a recompile replaces its course lines, bumps `version` and turns a
published result back into `compiled`, so the earlier published figures were lost. The new append-only table `ams_student_semester_result_versions` keeps a
snapshot of EVERY version that is published (written by `POST /results/coe/publish`), so published results stay traceable and "the latest PUBLISHED result" is
always available even while a revised result is being recompiled. Academic standing (F-grade progression rule) reads only this table.

Upgrade: creates the table and writes ONE `source = 'baseline'` row for every result that is published right now. A baseline row is a snapshot of the CURRENT
published state taken when this migration ran - NOT a reconstruction of history: if a result had been revised and republished before this migration, its earlier
published versions were overwritten in place by the old code and can NOT be recovered, so nothing is invented for them (the baseline row carries the result's current
`version` number, so any gap below it is visible). Its `published_at` is the result's recorded publication time (falling back to the compile time, then the migration
time, only when a published result has no recorded time). Versions published AFTER this migration are written by the application as `source = 'publish'`. No existing
row is modified.

Downgrade: drops the table, but REFUSES (RuntimeError, nothing changed) while any `source = 'publish'` row exists - those versions exist nowhere else - unless
AMS_ALLOW_DESTRUCTIVE_DOWNGRADE=1. Baseline rows alone can always be dropped: they can be rebuilt from the live published results.
"""
import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "0074_result_versions"
down_revision: Union[str, None] = "0073_login_otps"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "ams_student_semester_result_versions"
_LINES = ("jsonb_build_object('course_id', c.course_id, 'offering_id', c.offering_id, 'gradesheet_id', c.gradesheet_id, 'entry_id', c.entry_id, "
          "'course_number', c.course_number, 'course_title', c.course_title, 'department_name', c.department_name, 'credit_structure', c.credit_structure, "
          "'credits', c.credits, 'grade_letter', c.grade_letter, 'grade_points', c.grade_points, 'credit_points', c.credit_points, 'marks_percent', c.marks_percent)")


def upgrade() -> None:
    conn = op.get_bind()
    op.create_table(
        _TABLE,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("result_id", UUID(as_uuid=True), sa.ForeignKey("ams_student_semester_results.id", ondelete="CASCADE"), nullable=False),
        sa.Column("student_id", UUID(as_uuid=True), sa.ForeignKey("ams_users.id"), nullable=False),
        sa.Column("semester_id", UUID(as_uuid=True), sa.ForeignKey("ams_semesters.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("result_status", sa.String(30), nullable=False),
        sa.Column("gpa", sa.Numeric(12, 6), nullable=True),
        sa.Column("total_credits", sa.Numeric(8, 2), nullable=False, server_default="0"),
        sa.Column("total_grade_points", sa.Numeric(10, 3), nullable=False, server_default="0"),
        sa.Column("total_credit_points", sa.Numeric(12, 4), nullable=False, server_default="0"),
        sa.Column("withheld", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("f_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lines", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("compiled_by", UUID(as_uuid=True), sa.ForeignKey("ams_users.id"), nullable=True),
        sa.Column("compiled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("published_by", UUID(as_uuid=True), sa.ForeignKey("ams_users.id"), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(20), nullable=False, server_default="publish"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("result_id", "version", name="uq_result_version"),
        sa.CheckConstraint("source IN ('publish','baseline')", name="ck_result_version_source"),
    )
    op.create_index("ix_ams_student_semester_result_versions_result_id", _TABLE, ["result_id"])
    op.create_index("ix_result_version_student_semester", _TABLE, ["student_id", "semester_id", "published_at"])
    conn.exec_driver_sql(
        f"INSERT INTO {_TABLE} (id, result_id, student_id, semester_id, version, result_status, gpa, total_credits, total_grade_points, total_credit_points, withheld, f_count, lines, "
        "compiled_by, compiled_at, published_by, published_at, source) "
        "SELECT gen_random_uuid(), r.id, r.student_id, r.semester_id, r.version, r.result_status, r.gpa, r.total_credits, r.total_grade_points, r.total_credit_points, "
        "EXISTS (SELECT 1 FROM ams_student_semester_result_courses c WHERE c.result_id = r.id AND c.grade_letter IN ('AB', 'F', 'I', 'US')), "
        "(SELECT count(*) FROM ams_student_semester_result_courses c WHERE c.result_id = r.id AND c.grade_letter = 'F'), "
        f"COALESCE((SELECT jsonb_agg({_LINES} ORDER BY c.sort_order) FROM ams_student_semester_result_courses c WHERE c.result_id = r.id), '[]'::jsonb), "
        "r.compiled_by, r.compiled_at, r.published_by, COALESCE(r.published_at, r.compiled_at, now()), 'baseline' "
        "FROM ams_student_semester_results r WHERE r.status = 'published'")


def downgrade() -> None:
    conn = op.get_bind()
    n = conn.exec_driver_sql(f"SELECT count(*) FROM {_TABLE} WHERE source = 'publish'").scalar()
    if n and os.environ.get("AMS_ALLOW_DESTRUCTIVE_DOWNGRADE") != "1":
        raise RuntimeError(
            f"Refusing to downgrade: {_TABLE} holds {n} published result version(s) that exist nowhere else. Nothing was changed. "
            "Set AMS_ALLOW_DESTRUCTIVE_DOWNGRADE=1 only if losing that history is intended.")
    op.drop_index("ix_result_version_student_semester", table_name=_TABLE)
    op.drop_index("ix_ams_student_semester_result_versions_result_id", table_name=_TABLE)
    op.drop_table(_TABLE)
