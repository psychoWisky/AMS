"""Synopsis typed form + Thesis committee stage / AVFU library plagiarism report

Revision ID: 0066_synopsis_thesis_revision
Revises: 0065_sap_payment_close_guard

Synopsis (BUSINESS_LOGIC.md AB, revised):
* the PDF upload is replaced by typed items 2-7 of the AAU form (six TEXT columns on ams_synopses)
  plus the declaration checkbox (`declaration_accepted`);
* `ams_synopsis_approval_cycles.file_id` becomes NULLABLE — new cycles reference no uploaded file.
  `ams_synopsis_files` is kept (legacy, unused) because the production-cleanup script still names it.

Thesis (BUSINESS_LOGIC.md AD, revised):
* `ams_theses.library_software_name` (TEXT) / `library_word_count` — entered by the Librarian, printed on the
  generated Annexure-V report.
* `ams_theses.plagiarism_software_name` VARCHAR(200) -> TEXT: no length limit on typed Synopsis/Thesis inputs.
* The new Advisory Committee stage (`stage_type = 'committee_member'`, status `committee_pending`) and the new
  document type `plagiarism_library_avfu_report` need NO DDL: those columns are plain VARCHAR without CHECK
  constraints (see 0029/0036).

Downgrade drops the new columns (their data is lost) and restores NOT NULL on file_id, which fails if any
cycle was submitted from the typed form — by design, rather than silently deleting approval history.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0066_synopsis_thesis_revision"
down_revision: Union[str, None] = "0065_sap_payment_close_guard"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SYNOPSIS_TEXT_COLUMNS = ("intro_objectives", "work_resume", "technical_programme", "collaboration", "tentative_budget", "bibliography")


def upgrade() -> None:
    for name in _SYNOPSIS_TEXT_COLUMNS:
        op.add_column("ams_synopses", sa.Column(name, sa.Text(), nullable=True))
    op.add_column("ams_synopses", sa.Column("declaration_accepted", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    op.alter_column("ams_synopsis_approval_cycles", "file_id", existing_type=postgresql.UUID(as_uuid=True), nullable=True)
    op.add_column("ams_theses", sa.Column("library_software_name", sa.Text(), nullable=True))
    op.alter_column("ams_theses", "plagiarism_software_name", existing_type=sa.String(200), type_=sa.Text())
    op.add_column("ams_theses", sa.Column("library_word_count", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("ams_theses", "library_word_count")
    op.drop_column("ams_theses", "library_software_name")
    op.alter_column("ams_theses", "plagiarism_software_name", existing_type=sa.Text(), type_=sa.String(200))
    op.alter_column("ams_synopsis_approval_cycles", "file_id", existing_type=postgresql.UUID(as_uuid=True), nullable=False)
    op.drop_column("ams_synopses", "declaration_accepted")
    for name in reversed(_SYNOPSIS_TEXT_COLUMNS):
        op.drop_column("ams_synopses", name)
