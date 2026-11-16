"""configurable roll-number generation: configs, sequences, candidate calendar/config refs

Revision ID: 0050_roll_number_config
Revises: 0049_seed_incharge_roles
Create Date: 2026-11-13

Additive only — no existing row or constraint is changed:
  * `ams_roll_number_configs` — College + Programme -> code (never hard-deleted;
    one ACTIVE row per pair via a partial unique index; codes may be shared).
  * `ams_roll_number_sequences` — counter keyed (year, code), independent of any
    configuration id.
  * `ams_orientation_candidates.academic_calendar_id` / `.roll_config_id` —
    nullable FKs (NULL for every existing candidate; never backfilled/guessed).

No data is inserted and no roll number (ams_users.student_roll,
ams_orientation_candidates.roll_no) is read or written. No configuration is
seeded: which College + Programme owns a legacy code such as VMK is a decision
for Super Admin.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = '0050_roll_number_config'
down_revision: Union[str, None] = '0049_seed_incharge_roles'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'ams_roll_number_configs',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('college_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('ams_colleges.id'), nullable=False),
        sa.Column('program_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('ams_programs.id'), nullable=False),
        sa.Column('code', sa.String(20), nullable=False),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('created_by', postgresql.UUID(as_uuid=True), sa.ForeignKey('ams_users.id'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_by', postgresql.UUID(as_uuid=True), sa.ForeignKey('ams_users.id'), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_ams_roll_number_configs_college_id', 'ams_roll_number_configs', ['college_id'])
    op.create_index('ix_ams_roll_number_configs_program_id', 'ams_roll_number_configs', ['program_id'])
    op.create_index('ix_ams_roll_number_configs_code', 'ams_roll_number_configs', ['code'])
    op.create_index(
        'uq_roll_config_active_pair', 'ams_roll_number_configs', ['college_id', 'program_id'],
        unique=True, postgresql_where=sa.text('is_active'),
    )

    op.create_table(
        'ams_roll_number_sequences',
        sa.Column('year', sa.Integer(), nullable=False),
        sa.Column('code', sa.String(20), nullable=False),
        sa.Column('last_value', sa.Integer(), nullable=False, server_default='0'),
        sa.PrimaryKeyConstraint('year', 'code', name='pk_ams_roll_number_sequences'),
    )

    op.add_column('ams_orientation_candidates', sa.Column(
        'academic_calendar_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('ams_academic_calendars.id'), nullable=True))
    op.add_column('ams_orientation_candidates', sa.Column(
        'roll_config_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('ams_roll_number_configs.id'), nullable=True))
    op.create_index('ix_ams_orientation_candidates_academic_calendar_id', 'ams_orientation_candidates', ['academic_calendar_id'])
    op.create_index('ix_ams_orientation_candidates_roll_config_id', 'ams_orientation_candidates', ['roll_config_id'])


def downgrade() -> None:
    op.drop_index('ix_ams_orientation_candidates_roll_config_id', table_name='ams_orientation_candidates')
    op.drop_index('ix_ams_orientation_candidates_academic_calendar_id', table_name='ams_orientation_candidates')
    op.drop_column('ams_orientation_candidates', 'roll_config_id')
    op.drop_column('ams_orientation_candidates', 'academic_calendar_id')
    op.drop_table('ams_roll_number_sequences')
    op.drop_index('uq_roll_config_active_pair', table_name='ams_roll_number_configs')
    op.drop_index('ix_ams_roll_number_configs_code', table_name='ams_roll_number_configs')
    op.drop_index('ix_ams_roll_number_configs_program_id', table_name='ams_roll_number_configs')
    op.drop_index('ix_ams_roll_number_configs_college_id', table_name='ams_roll_number_configs')
    op.drop_table('ams_roll_number_configs')
