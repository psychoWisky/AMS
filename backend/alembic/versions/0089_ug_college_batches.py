"""UG moderation and batch review per college: a batch is now (academic year, programme, professional year, COLLEGE)

Revision ID: 0089_ug_college_batches
Revises: 0088_dean_roles
Create Date: 2026-12-13

A programme offered by more than one college (e.g. the BVSc in two Veterinary colleges) has one moderation committee and one batch review PER COLLEGE: each college's Dean
moderates their own students. `college_id` is added to `ams_ug_moderation_committees` and `ams_ug_batch_reviews` (NOT NULL, FK to `ams_colleges`) and the batch unique keys gain it.
Existing rows are backfilled from the college of the students whose year results the batch holds, else from the programme's only college; the migration is REFUSED (nothing changes)
if a row cannot be resolved that way. Year results need no change: a result belongs to the college of its student.

Downgrade: refused while a batch exists for more than one college; otherwise drops the column and restores the old unique keys.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0089_ug_college_batches"
down_revision: Union[str, None] = "0088_dean_roles"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = (("ams_ug_moderation_committees", "uq_ug_moderation_committee_batch"), ("ams_ug_batch_reviews", "uq_ug_batch_review_batch"))
_OLD = ("calendar_id", "program_id", "professional_year")


def upgrade() -> None:
    conn = op.get_bind()
    for table, uq in _TABLES:
        op.add_column(table, sa.Column("college_id", sa.dialects.postgresql.UUID(as_uuid=True), sa.ForeignKey("ams_colleges.id", ondelete="RESTRICT"), nullable=True))
        # 1. the one college of the students whose results the batch holds
        conn.execute(sa.text(f"""
            UPDATE {table} t SET college_id = x.college_id FROM (
                SELECT r.calendar_id, r.program_id, r.professional_year, (array_agg(DISTINCT u.college_id))[1] AS college_id, count(DISTINCT u.college_id) AS n
                FROM ams_ug_year_results r JOIN ams_users u ON u.id = r.student_id WHERE u.college_id IS NOT NULL GROUP BY 1, 2, 3) x
            WHERE x.calendar_id = t.calendar_id AND x.program_id = t.program_id AND x.professional_year = t.professional_year AND x.n = 1 AND t.college_id IS NULL"""))
        # 2. else the programme's only college
        conn.execute(sa.text(f"""
            UPDATE {table} t SET college_id = (SELECT (array_agg(cp.college_id))[1] FROM ams_college_programs cp WHERE cp.program_id = t.program_id HAVING count(*) = 1)
            WHERE t.college_id IS NULL"""))
        left = conn.execute(sa.text(f"SELECT count(*) FROM {table} WHERE college_id IS NULL")).scalar_one()
        if left:
            raise RuntimeError(f"Refusing to proceed: {left} row(s) of {table} cannot be given a college (students in several colleges or a programme with several). Resolve them first.")
        op.alter_column(table, "college_id", nullable=False)
        op.drop_constraint(uq, table, type_="unique")
        op.create_unique_constraint(uq, table, [*_OLD, "college_id"])


def downgrade() -> None:
    conn = op.get_bind()
    for table, uq in _TABLES:
        dup = conn.execute(sa.text(f"SELECT count(*) FROM (SELECT 1 FROM {table} GROUP BY calendar_id, program_id, professional_year HAVING count(*) > 1) d")).scalar_one()
        if dup:
            raise RuntimeError(f"Refusing to downgrade: {dup} batch(es) in {table} exist for more than one college. Merge or remove them first.")
        op.drop_constraint(uq, table, type_="unique")
        op.drop_column(table, "college_id")
        op.create_unique_constraint(uq, table, list(_OLD))
