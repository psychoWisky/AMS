"""Allow several NEW gradesheets per course offering (partial allocation of the registered students)

Revision ID: 0072_multiple_new_gradesheets
Revises: 0071_seed_sap_admin_user

Business rule (confirmed): a Course Teacher may create a New gradesheet for a SUBSET of the registered students and later create further New gradesheets for the
remaining students. Until now the database allowed exactly one New gradesheet per offering through the partial unique index `uq_gradesheet_new_per_offering`
(`ams_grade_sheets (offering_id) WHERE gradesheet_type = 'new'`, created by 0042). This migration DROPS that index; the model's matching `Index(...)` is removed too.

What replaces the guarantee: a student may be on only ONE New gradesheet of a course. That is enforced by the application, in `POST /grading/sheets`, inside the
transaction that inserts the entries, under a row lock on the course offering (so concurrent requests cannot allocate the same student twice). A student already on
any New gradesheet of the course counts as covered whatever its status (draft, pending, approved or reverted).

Data: no row is read or changed by the upgrade.

Downgrade: recreates the old unique index, but ONLY while no offering has more than one New gradesheet. Otherwise it refuses (RuntimeError) BEFORE running any
statement, so nothing is partially changed (and the whole migration chain runs in one transaction anyway). Sheets created under the new rule cannot be squeezed back
into "one per course" without rewriting history, so they have to be handled deliberately first.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0072_multiple_new_gradesheets"
down_revision: Union[str, None] = "0071_seed_sap_admin_user"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX = "uq_gradesheet_new_per_offering"


def upgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {_INDEX}")


def downgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.text(
        "SELECT offering_id, count(*) AS n FROM ams_grade_sheets WHERE gradesheet_type = 'new' GROUP BY offering_id HAVING count(*) > 1 ORDER BY n DESC")).all()
    if rows:
        raise RuntimeError(
            f"Refusing to downgrade: {len(rows)} course offering(s) have more than one New gradesheet (e.g. {rows[0][0]} has {rows[0][1]}). "
            "The old rule allows exactly one New gradesheet per course; the existing sheets cannot be merged or removed automatically. Nothing was changed.")
    op.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {_INDEX} ON ams_grade_sheets (offering_id) WHERE gradesheet_type = 'new'")
