"""UG (undergraduate) professional-year workflow

Revision ID: 0076_ug_workflow
Revises: 0075_sap_academic_integration

* `ams_course_offerings.professional_year` / `ug_program_id` (nullable): an offering is a UG offering exactly when both are set (CHECK keeps them together; year 1-4).
* `ams_grade_sheets.scheme` (`standard` default / `ug`): existing rows are `standard`; nothing about a PG/PhD gradesheet changes.
* `ams_ug_year_assignments`: the explicit current professional year (1-4) of a UG student (one row per student; changed by an administrator, audited).
* `ams_ug_entry_outcomes`: the calculated outcome of a UG gradesheet entry (best-two internal, practical /40, theory /60, total /100, independent pass flags).
* `ams_ug_year_results` / `ams_ug_year_result_courses`: the compiled / published professional-year result and its course lines.

Upgrade only adds nullable columns, a defaulted column and new tables; no row is modified.
Downgrade REFUSES (RuntimeError, nothing changed) while any UG data exists (a UG offering, a UG gradesheet, an assignment, an outcome or a result) unless
AMS_ALLOW_DESTRUCTIVE_DOWNGRADE=1 is set, in which case those rows and objects are dropped.
"""
import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "0076_ug_workflow"
down_revision: Union[str, None] = "0075_sap_academic_integration"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("ams_course_offerings", sa.Column("professional_year", sa.Integer(), nullable=True))
    op.add_column("ams_course_offerings", sa.Column("ug_program_id", UUID(as_uuid=True), sa.ForeignKey("ams_programs.id", ondelete="RESTRICT"), nullable=True))
    op.create_check_constraint("ck_offering_ug_together", "ams_course_offerings", "(professional_year IS NULL) = (ug_program_id IS NULL)")
    op.create_check_constraint("ck_offering_ug_year", "ams_course_offerings", "professional_year IS NULL OR professional_year BETWEEN 1 AND 4")
    op.create_index("uq_offering_ug_course_section", "ams_course_offerings", ["calendar_id", "ug_program_id", "professional_year", "course_id", sa.text("coalesce(section, '')")],
                    unique=True, postgresql_where=sa.text("professional_year IS NOT NULL"))
    op.add_column("ams_grade_sheets", sa.Column("scheme", sa.String(20), nullable=False, server_default="standard"))
    op.create_check_constraint("ck_grade_sheet_scheme", "ams_grade_sheets", "scheme IN ('standard','ug')")

    op.create_table(
        "ams_ug_year_assignments",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("student_id", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("professional_year", sa.Integer(), nullable=False),
        sa.Column("remark", sa.Text()),
        sa.Column("updated_by", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="RESTRICT")),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("student_id", name="uq_ug_year_assignment_student"),
        sa.CheckConstraint("professional_year BETWEEN 1 AND 4", name="ck_ug_year_assignment_year"),
    )
    op.create_table(
        "ams_ug_entry_outcomes",
        sa.Column("entry_id", UUID(as_uuid=True), sa.ForeignKey("ams_grade_entries.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("internal_20", sa.Numeric(12, 6), nullable=False),
        sa.Column("practical_40", sa.Numeric(12, 6), nullable=False),
        sa.Column("theory_papers_40", sa.Numeric(12, 6), nullable=False),
        sa.Column("theory_60", sa.Numeric(12, 6), nullable=False),
        sa.Column("total_100", sa.Numeric(12, 6), nullable=False),
        sa.Column("practical_pass", sa.Boolean(), nullable=False),
        sa.Column("theory_pass", sa.Boolean(), nullable=False),
        sa.Column("course_pass", sa.Boolean(), nullable=False),
        sa.Column("entered_by", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="RESTRICT")),
        sa.Column("computed_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "ams_ug_year_results",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("student_id", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("program_id", UUID(as_uuid=True), sa.ForeignKey("ams_programs.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("calendar_id", UUID(as_uuid=True), sa.ForeignKey("ams_academic_calendars.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("professional_year", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("student_name", sa.String(300)),
        sa.Column("student_roll", sa.String(50)),
        sa.Column("program_name", sa.String(200)),
        sa.Column("academic_year", sa.String(20)),
        sa.Column("compiled_by", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="RESTRICT")),
        sa.Column("compiled_at", sa.DateTime(timezone=True)),
        sa.Column("published_by", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="RESTRICT")),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("student_id", "calendar_id", "professional_year", name="uq_ug_year_result"),
        sa.CheckConstraint("professional_year BETWEEN 1 AND 4", name="ck_ug_year_result_year"),
        sa.CheckConstraint("outcome IN ('pass','withheld')", name="ck_ug_year_result_outcome"),
        sa.CheckConstraint("status IN ('compiled','published')", name="ck_ug_year_result_status"),
    )
    op.create_index("ix_ams_ug_year_results_student_id", "ams_ug_year_results", ["student_id"])
    op.create_table(
        "ams_ug_year_result_courses",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("result_id", UUID(as_uuid=True), sa.ForeignKey("ams_ug_year_results.id", ondelete="CASCADE"), nullable=False),
        sa.Column("offering_id", UUID(as_uuid=True), sa.ForeignKey("ams_course_offerings.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("course_id", UUID(as_uuid=True), sa.ForeignKey("ams_courses.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("gradesheet_id", UUID(as_uuid=True), sa.ForeignKey("ams_grade_sheets.id", ondelete="SET NULL")),
        sa.Column("entry_id", UUID(as_uuid=True), sa.ForeignKey("ams_grade_entries.id", ondelete="SET NULL")),
        sa.Column("course_number", sa.String(50), nullable=False),
        sa.Column("course_title", sa.String(300), nullable=False),
        sa.Column("marks", JSONB(), nullable=False),
        sa.Column("internal_20", sa.Numeric(12, 6), nullable=False),
        sa.Column("practical_40", sa.Numeric(12, 6), nullable=False),
        sa.Column("theory_papers_40", sa.Numeric(12, 6), nullable=False),
        sa.Column("theory_60", sa.Numeric(12, 6), nullable=False),
        sa.Column("total_100", sa.Numeric(12, 6), nullable=False),
        sa.Column("practical_pass", sa.Boolean(), nullable=False),
        sa.Column("theory_pass", sa.Boolean(), nullable=False),
        sa.Column("course_pass", sa.Boolean(), nullable=False),
        sa.Column("sort_order", sa.Integer()),
        sa.UniqueConstraint("result_id", "offering_id", name="uq_ug_result_course_offering"),
    )
    op.create_index("ix_ams_ug_year_result_courses_result_id", "ams_ug_year_result_courses", ["result_id"])
    op.create_index("ix_ug_result_course_entry", "ams_ug_year_result_courses", ["entry_id"])


def downgrade() -> None:
    bind = op.get_bind()
    counts = {
        "UG offering(s)": "select count(*) from ams_course_offerings where professional_year is not null",
        "UG gradesheet(s)": "select count(*) from ams_grade_sheets where scheme = 'ug'",
        "professional-year assignment(s)": "select count(*) from ams_ug_year_assignments",
        "UG course outcome(s)": "select count(*) from ams_ug_entry_outcomes",
        "UG professional-year result(s)": "select count(*) from ams_ug_year_results",
    }
    found = {k: bind.execute(sa.text(q)).scalar() for k, q in counts.items()}
    if any(found.values()) and os.environ.get("AMS_ALLOW_DESTRUCTIVE_DOWNGRADE") != "1":
        raise RuntimeError("Refusing to downgrade 0076_ug_workflow: it would destroy UG data (" + ", ".join(f"{n} {k}" for k, n in found.items() if n)
                           + "). Nothing was changed. Set AMS_ALLOW_DESTRUCTIVE_DOWNGRADE=1 to drop it deliberately.")
    if any(found.values()):
        bind.execute(sa.text("delete from ams_grade_sheets where scheme = 'ug'"))   # cascades to its components, entries (and outcomes), cycles and stages
        bind.execute(sa.text("delete from ams_student_enrollments where offering_id in (select id from ams_course_offerings where professional_year is not null)"))
        bind.execute(sa.text("delete from ams_offering_faculty where offering_id in (select id from ams_course_offerings where professional_year is not null)"))
        bind.execute(sa.text("delete from ams_ug_year_result_courses"))
        bind.execute(sa.text("delete from ams_course_offerings where professional_year is not null"))
    op.drop_table("ams_ug_year_result_courses")
    op.drop_table("ams_ug_year_results")
    op.drop_table("ams_ug_entry_outcomes")
    op.drop_table("ams_ug_year_assignments")
    op.drop_constraint("ck_grade_sheet_scheme", "ams_grade_sheets", type_="check")
    op.drop_column("ams_grade_sheets", "scheme")
    op.drop_index("uq_offering_ug_course_section", table_name="ams_course_offerings")
    op.drop_constraint("ck_offering_ug_year", "ams_course_offerings", type_="check")
    op.drop_constraint("ck_offering_ug_together", "ams_course_offerings", type_="check")
    op.drop_column("ams_course_offerings", "ug_program_id")
    op.drop_column("ams_course_offerings", "professional_year")
