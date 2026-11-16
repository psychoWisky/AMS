"""database-level guard: no two students may hold numerically equivalent YEAR-CODE-N roll numbers

Revision ID: 0051_roll_equiv_guard
Revises: 0050_roll_number_config
Create Date: 2026-11-13

`ams_users.student_roll` is already UNIQUE (exact string). That does not stop two rolls that are the
same NUMBER written differently (`2026-VMK-7` and `2026-VMK-007`), and an application-level check alone
races when two transactions each pass it before either commits. This adds a partial UNIQUE expression
index over rolls of the exact shape `YYYY-CODE-<digits>`, keyed on the roll with leading zeros removed
from the sequence. Rolls of any other (legacy) shape are not covered and are never touched.

Additive only: no roll number is read for rewriting or modified. If the target database already holds
equivalent duplicates the migration STOPS with a clear message instead of changing data — resolve those
rolls first (Super Admin correction), then re-run.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0051_roll_equiv_guard'
down_revision: Union[str, None] = '0050_roll_number_config'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SHAPE = r"^[0-9]{4}-[A-Za-z0-9]{1,20}-[0-9]+$"
_KEY = r"regexp_replace(student_roll, '^([0-9]{4}-[A-Za-z0-9]{1,20}-)0*([0-9]+)$', '\1\2')"


def upgrade() -> None:
    bind = op.get_bind()
    groups = bind.execute(sa.text(
        f"SELECT count(*) FROM (SELECT {_KEY} AS k FROM ams_users WHERE student_roll ~ '{_SHAPE}' "
        "GROUP BY 1 HAVING count(*) > 1) t"
    )).scalar_one()
    if groups:
        raise RuntimeError(
            f"Cannot add the roll-number equivalence guard: {groups} group(s) of numerically equivalent roll numbers "
            "(e.g. 2026-VMK-7 and 2026-VMK-007) already exist in ams_users. Correct them first; no data was changed."
        )
    op.execute(sa.text(
        f"CREATE UNIQUE INDEX uq_ams_users_student_roll_equivalent ON ams_users (({_KEY})) WHERE student_roll ~ '{_SHAPE}'"
    ))


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS uq_ams_users_student_roll_equivalent"))
