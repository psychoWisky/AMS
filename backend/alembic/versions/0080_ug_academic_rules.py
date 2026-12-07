"""UG academic rules: numerical grade points / GPA, P / F / AB outcomes, supplementary and make-up attempts, result history

Revision ID: 0080_ug_academic_rules
Revises: 0079_research_credits

* `ams_ug_entry_outcomes`: `status` (pass / F / P / AB), `percent`, `grade_point`; the converted figures and pass flags become nullable (a P / absent entry has no marks).
* `ams_ug_year_results`: outcome also `repeat_year`; `gpa`, `total_credits`, `total_credit_points`, `obligations`.
* `ams_ug_year_result_courses`: `status`, `percent`, `grade_point`, `credits`, `credit_points`, `attempt_kind`, `attempt_no`, `calendar_id`; figures nullable.
* `ams_ug_year_result_versions`: every superseded version of a result (nothing is overwritten).
* `ams_grade_entry_marks.carried_from_entry_id`: a UG supplementary / make-up entry repeats only the failed / missed components; the other marks are copies that point at the entry where they were earned.
* UG gradesheets: `practical_pass_marks` now holds the teacher-chosen RAW pass mark of a practical examination (the previous 20 / 40 rule = half the raw maximum).

Existing rows are backfilled from their own figures (no PG/PhD row is touched): a passing course gets percent = round(total) and grade point = percent / 10 truncated to 3 dp, a failed
one 0. Downgrade REFUSES (nothing changed) while any data that only exists after this revision is present (P / AB outcomes, supplementary / make-up sheets, repeat-year results,
result versions) unless AMS_ALLOW_DESTRUCTIVE_DOWNGRADE=1, in which case that data is removed.
"""
import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "0080_ug_academic_rules"
down_revision: Union[str, None] = "0079_research_credits"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NUM = ("internal_20", "practical_40", "theory_papers_40", "theory_60", "total_100")


def upgrade() -> None:
    # outcomes
    op.add_column("ams_ug_entry_outcomes", sa.Column("status", sa.String(4), nullable=False, server_default="pass"))
    op.add_column("ams_ug_entry_outcomes", sa.Column("percent", sa.Numeric(5, 2)))
    op.add_column("ams_ug_entry_outcomes", sa.Column("grade_point", sa.Numeric(6, 3)))
    op.execute("update ams_ug_entry_outcomes set status = case when course_pass then 'pass' else 'F' end, percent = round(total_100, 2)")
    op.execute("update ams_ug_entry_outcomes set grade_point = case when status = 'pass' then trunc(percent / 10, 3) else 0 end")
    op.create_check_constraint("ck_ug_outcome_status", "ams_ug_entry_outcomes", "status IN ('pass','F','P','AB')")
    for c in (*_NUM, "practical_pass", "theory_pass", "course_pass"):
        op.alter_column("ams_ug_entry_outcomes", c, nullable=True)
    # result lines
    for name, typ in (("percent", sa.Numeric(5, 2)), ("grade_point", sa.Numeric(6, 3)), ("credits", sa.Numeric(6, 2)), ("credit_points", sa.Numeric(12, 4))):
        op.add_column("ams_ug_year_result_courses", sa.Column(name, typ))
    op.add_column("ams_ug_year_result_courses", sa.Column("status", sa.String(4), nullable=False, server_default="pass"))
    op.add_column("ams_ug_year_result_courses", sa.Column("attempt_kind", sa.String(10), nullable=False, server_default="new"))
    op.add_column("ams_ug_year_result_courses", sa.Column("attempt_no", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("ams_ug_year_result_courses", sa.Column("calendar_id", UUID(as_uuid=True), sa.ForeignKey("ams_academic_calendars.id", ondelete="RESTRICT")))
    op.execute("update ams_ug_year_result_courses l set status = case when l.course_pass then 'pass' else 'F' end, percent = round(l.total_100, 2), "
               "credits = (select c.credit_theory + c.credit_practical from ams_courses c where c.id = l.course_id), "
               "calendar_id = (select r.calendar_id from ams_ug_year_results r where r.id = l.result_id)")
    op.execute("update ams_ug_year_result_courses set grade_point = case when status = 'pass' then trunc(percent / 10, 3) else 0 end")
    op.execute("update ams_ug_year_result_courses set credit_points = grade_point * credits")
    op.create_check_constraint("ck_ug_result_course_status", "ams_ug_year_result_courses", "status IN ('pass','F','P','AB')")
    for c in (*_NUM, "practical_pass", "theory_pass", "course_pass"):
        op.alter_column("ams_ug_year_result_courses", c, nullable=True)
    # results
    op.add_column("ams_ug_year_results", sa.Column("gpa", sa.Numeric(12, 6)))
    op.add_column("ams_ug_year_results", sa.Column("total_credits", sa.Numeric(8, 2)))
    op.add_column("ams_ug_year_results", sa.Column("total_credit_points", sa.Numeric(12, 4)))
    op.add_column("ams_ug_year_results", sa.Column("obligations", JSONB(), nullable=False, server_default="[]"))
    op.drop_constraint("ck_ug_year_result_outcome", "ams_ug_year_results", type_="check")
    op.create_check_constraint("ck_ug_year_result_outcome", "ams_ug_year_results", "outcome IN ('pass','withheld','repeat_year')")
    op.execute("update ams_ug_year_results r set total_credits = s.c, total_credit_points = s.p, gpa = case when s.c > 0 then trunc(s.p / s.c, 6) end "
               "from (select result_id, sum(credits) c, sum(credit_points) p from ams_ug_year_result_courses group by result_id) s where s.result_id = r.id and r.outcome = 'pass'")
    op.create_table(
        "ams_ug_year_result_versions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("result_id", UUID(as_uuid=True), sa.ForeignKey("ams_ug_year_results.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("gpa", sa.Numeric(12, 6)),
        sa.Column("snapshot", JSONB(), nullable=False),
        sa.Column("compiled_at", sa.DateTime(timezone=True)),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("superseded_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("result_id", "version", name="uq_ug_result_version"),
    )
    op.create_index("ix_ams_ug_year_result_versions_result_id", "ams_ug_year_result_versions", ["result_id"])
    op.add_column("ams_grade_entry_marks", sa.Column("carried_from_entry_id", UUID(as_uuid=True), sa.ForeignKey("ams_grade_entries.id", ondelete="SET NULL")))
    # the practical pass mark is now the teacher-chosen RAW mark of one practical examination: the confirmed 20 / 40 rule is half of the raw maximum
    op.execute("update ams_grade_sheets s set practical_pass_marks = (select c.max_marks / 2 from ams_gradesheet_components c where c.sheet_id = s.id and c.code = 'pr1') "
               "where s.scheme = 'ug' and exists (select 1 from ams_gradesheet_components c where c.sheet_id = s.id and c.code = 'pr1')")


def downgrade() -> None:
    bind = op.get_bind()
    counts = {
        "P / AB / no-marks course outcome(s)": "select count(*) from ams_ug_entry_outcomes where status in ('P','AB') or total_100 is null",
        "no-marks result line(s)": "select count(*) from ams_ug_year_result_courses where total_100 is null",
        "supplementary / make-up UG gradesheet(s)": "select count(*) from ams_grade_sheets where scheme = 'ug' and gradesheet_type <> 'new'",
        "repeat-year result(s)": "select count(*) from ams_ug_year_results where outcome = 'repeat_year'",
        "result version(s)": "select count(*) from ams_ug_year_result_versions",
    }
    found = {k: bind.execute(sa.text(q)).scalar() for k, q in counts.items()}
    if any(found.values()) and os.environ.get("AMS_ALLOW_DESTRUCTIVE_DOWNGRADE") != "1":
        raise RuntimeError("Refusing to downgrade 0080_ug_academic_rules: it would destroy UG academic-rule data (" + ", ".join(f"{n} {k}" for k, n in found.items() if n)
                           + "). Nothing was changed. Set AMS_ALLOW_DESTRUCTIVE_DOWNGRADE=1 to drop it deliberately.")
    if any(found.values()):
        bind.execute(sa.text("delete from ams_grade_sheets where scheme = 'ug' and gradesheet_type <> 'new'"))    # cascades to its entries and outcomes
        bind.execute(sa.text("delete from ams_ug_entry_outcomes where status in ('P','AB') or total_100 is null"))
        bind.execute(sa.text("delete from ams_ug_year_results where outcome = 'repeat_year'"))                    # cascades to its lines and versions
    bind.execute(sa.text("delete from ams_ug_year_result_courses where total_100 is null"))
    bind.execute(sa.text("delete from ams_ug_entry_outcomes where total_100 is null"))
    bind.execute(sa.text("update ams_ug_year_results set outcome = 'withheld' where outcome not in ('pass','withheld')"))
    op.execute("update ams_grade_sheets set practical_pass_marks = 20 where scheme = 'ug'")
    op.drop_column("ams_grade_entry_marks", "carried_from_entry_id")
    op.drop_table("ams_ug_year_result_versions")
    for c in ("obligations", "total_credit_points", "total_credits", "gpa"):
        op.drop_column("ams_ug_year_results", c)
    op.drop_constraint("ck_ug_year_result_outcome", "ams_ug_year_results", type_="check")
    op.create_check_constraint("ck_ug_year_result_outcome", "ams_ug_year_results", "outcome IN ('pass','withheld')")
    for t in ("ams_ug_year_result_courses", "ams_ug_entry_outcomes"):
        for c in (*_NUM, "practical_pass", "theory_pass", "course_pass"):
            op.alter_column(t, c, nullable=False)
    op.drop_constraint("ck_ug_result_course_status", "ams_ug_year_result_courses", type_="check")
    for c in ("calendar_id", "attempt_no", "attempt_kind", "status", "credit_points", "credits", "grade_point", "percent"):
        op.drop_column("ams_ug_year_result_courses", c)
    op.drop_constraint("ck_ug_outcome_status", "ams_ug_entry_outcomes", type_="check")
    for c in ("grade_point", "percent", "status"):
        op.drop_column("ams_ug_entry_outcomes", c)
