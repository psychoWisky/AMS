"""UG non-credit (S / US) outcomes, the NCC course marker, the VCC internship and the final consolidated result

Revision ID: 0086_ug_noncredit_ncc_internship
Revises: 0085_ug_repeat_overrides
Create Date: 2026-12-10

1. ck_ug_outcome_status / ck_ug_result_course_status are WIDENED to add S and US (UG tables only - PG/PhD grade tables are untouched). Widening never rejects a row.
2. ams_courses.is_ncc (default false: every existing course is unchanged) and ams_ug_year_result_courses.ncc.
3. Internship batches, records (attempt 1 or 2 only), record versions and the final consolidated result.
Downgrade refuses while any S / US UG outcome exists (narrowing the CHECK would fail on them).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "0086_ug_noncredit_ncc_internship"
down_revision: Union[str, None] = "0085_ug_repeat_overrides"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_WIDE, _NARROW = "status IN ('pass','F','P','AB','S','US')", "status IN ('pass','F','P','AB')"


def _u(name, target, nullable=True, ondelete="RESTRICT"):
    return sa.Column(name, UUID(as_uuid=True), sa.ForeignKey(target, ondelete=ondelete), nullable=nullable)


def upgrade() -> None:
    for table, ck in (("ams_ug_entry_outcomes", "ck_ug_outcome_status"), ("ams_ug_year_result_courses", "ck_ug_result_course_status")):
        op.drop_constraint(ck, table, type_="check")
        op.create_check_constraint(ck, table, _WIDE)
    op.add_column("ams_courses", sa.Column("is_ncc", sa.Boolean, nullable=False, server_default="false"))
    op.add_column("ams_ug_year_result_courses", sa.Column("ncc", sa.Boolean, nullable=False, server_default="false"))
    op.create_table(
        "ams_ug_internship_batches",
        sa.Column("id", UUID(as_uuid=True), primary_key=True), _u("program_id", "ams_programs.id", False), _u("calendar_id", "ams_academic_calendars.id", False),
        sa.Column("title", sa.String(200)), sa.Column("status", sa.String(20), nullable=False, server_default="with_vcc"), sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        _u("forwarded_by", "ams_users.id"), sa.Column("forwarded_at", sa.DateTime(timezone=True)), _u("submitted_by", "ams_users.id"), sa.Column("submitted_at", sa.DateTime(timezone=True)),
        sa.Column("returned_remark", sa.Text), _u("compiled_by", "ams_users.id"), sa.Column("compiled_at", sa.DateTime(timezone=True)),
        _u("published_by", "ams_users.id"), sa.Column("published_at", sa.DateTime(timezone=True)), sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('with_vcc','submitted','compiled','published')", name="ck_ug_internship_batch_status"),
    )
    op.create_table(
        "ams_ug_internship_records",
        sa.Column("id", UUID(as_uuid=True), primary_key=True), _u("batch_id", "ams_ug_internship_batches.id", False), _u("student_id", "ams_users.id", False),
        sa.Column("attempt_no", sa.Integer, nullable=False, server_default="1"), sa.Column("result", sa.String(2)), sa.Column("remark", sa.Text),
        _u("entered_by", "ams_users.id"), sa.Column("entered_at", sa.DateTime(timezone=True)), sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("batch_id", "student_id", name="uq_ug_internship_record_batch_student"),
        sa.UniqueConstraint("student_id", "attempt_no", name="uq_ug_internship_record_attempt"),
        sa.CheckConstraint("attempt_no IN (1, 2)", name="ck_ug_internship_record_attempt"),
        sa.CheckConstraint("result IS NULL OR result IN ('S','US')", name="ck_ug_internship_record_result"),
    )
    op.create_index("ix_ams_ug_internship_records_batch_id", "ams_ug_internship_records", ["batch_id"])
    op.create_index("ix_ams_ug_internship_records_student_id", "ams_ug_internship_records", ["student_id"])
    op.create_table(
        "ams_ug_internship_record_versions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True), _u("record_id", "ams_ug_internship_records.id", False, "CASCADE"),
        sa.Column("batch_version", sa.Integer, nullable=False), sa.Column("result", sa.String(2)), sa.Column("remark", sa.Text),
        _u("entered_by", "ams_users.id"), sa.Column("entered_at", sa.DateTime(timezone=True)), sa.Column("superseded_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_ams_ug_internship_record_versions_record_id", "ams_ug_internship_record_versions", ["record_id"])
    op.create_table(
        "ams_ug_final_results",
        sa.Column("id", UUID(as_uuid=True), primary_key=True), _u("student_id", "ams_users.id", False), _u("batch_id", "ams_ug_internship_batches.id", False),
        _u("record_id", "ams_ug_internship_records.id", False), sa.Column("internship_status", sa.String(30), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="compiled"), sa.Column("cgpa", sa.Numeric(12, 6)), sa.Column("snapshot", JSONB, nullable=False, server_default="{}"),
        _u("compiled_by", "ams_users.id"), sa.Column("compiled_at", sa.DateTime(timezone=True)), _u("published_by", "ams_users.id"), sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("record_id", name="uq_ug_final_result_record"),
        sa.CheckConstraint("status IN ('compiled','published')", name="ck_ug_final_result_status"),
        sa.CheckConstraint("internship_status IN ('completed','repeat_internship','internship_unresolved')", name="ck_ug_final_result_internship"),
    )


def downgrade() -> None:
    conn = op.get_bind()
    n = conn.execute(sa.text("SELECT (SELECT count(*) FROM ams_ug_entry_outcomes WHERE status IN ('S','US')) + "
                             "(SELECT count(*) FROM ams_ug_year_result_courses WHERE status IN ('S','US'))")).scalar_one()
    if n:
        raise RuntimeError(f"Refusing to downgrade: {n} UG S / US outcome row(s) exist.")
    op.drop_table("ams_ug_final_results")
    op.drop_table("ams_ug_internship_record_versions")
    op.drop_table("ams_ug_internship_records")
    op.drop_table("ams_ug_internship_batches")
    op.drop_column("ams_ug_year_result_courses", "ncc")
    op.drop_column("ams_courses", "is_ncc")
    for table, ck in (("ams_ug_entry_outcomes", "ck_ug_outcome_status"), ("ams_ug_year_result_courses", "ck_ug_result_course_status")):
        op.drop_constraint(ck, table, type_="check")
        op.create_check_constraint(ck, table, _NARROW)
