"""Three college Deans: `DEAN_VETERINARY`, `DEAN_FISHERY`, `ASSOCIATE_DEAN` replace the single `DEAN` ("Dean (UG)"); a college on the role assignment

Revision ID: 0088_dean_roles
Revises: 0087_ug_batch_review
Create Date: 2026-12-13

1. `ams_user_role` loses `DEAN` and gains the three Dean roles by the create-cast-rename rebuild of 0083 (reusing 0061's `_rebuild_enum`; the deferred SAP exclusivity
   triggers are dropped and re-created around it). Refused while any account holds `DEAN`. The three are SINGLE-HOLDER (one Dean Veterinary, one Dean Fishery, one Associate Dean).
2. `ams_user_role_assignments.college_id` (nullable FK to `ams_colleges`): REQUIRED for the three Dean roles and NULL for every other role (check constraint); a college has at most
   one Dean (partial unique index). The Super Admin chooses the college when granting the role.
3. Role master rows (`ams_roles`): `DEAN` ("Dean (UG)") removed, the three new rows added.

Downgrade: refused while any account holds one of the three roles; then drops the column / index / constraint and rebuilds the type with `DEAN`.
"""
import importlib.util
import uuid
from pathlib import Path
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0088_dean_roles"
down_revision: Union[str, None] = "0087_ug_batch_review"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NEW = (("DEAN_VETERINARY", "Dean Veterinary"), ("DEAN_FISHERY", "Dean Fishery"), ("ASSOCIATE_DEAN", "Associate Dean"))
_NEW_CODES = tuple(c for c, _ in _NEW)
_IN_NEW = ", ".join(f"'{c}'" for c in _NEW_CODES)
_CHECK, _UNIQUE = "ck_role_assignment_dean_college", "uq_role_assignment_dean_college"


def _rev(name: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _holders(conn, codes) -> int:
    return sum(conn.execute(sa.text("SELECT (SELECT count(*) FROM ams_users WHERE role::text = :c) + (SELECT count(*) FROM ams_user_role_assignments WHERE role::text = :c)"),
                            {"c": c}).scalar_one() for c in codes)


def upgrade() -> None:
    conn = op.get_bind()
    m52, m61 = _rev("0052_sap_security_spine"), _rev("0061_sap_finance_role")
    before = m52._NEW_VALUES + (m61._CODE, "DEAN", "VCC_DIRECTOR")
    current = m61._labels(conn)
    if current != list(before):
        raise RuntimeError(f"Refusing to proceed: ams_user_role is {current}, expected exactly {list(before)}.")
    if n := _holders(conn, ("DEAN",)):
        raise RuntimeError(f"Refusing to proceed: {n} account(s)/assignment(s) hold DEAN. Move them to one of the new Dean roles first.")
    values = m52._NEW_VALUES + (m61._CODE, "VCC_DIRECTOR") + _NEW_CODES
    m61._rebuild_enum(conn, m52, values, f"{m52._SINGLE_HOLDER_ROLES}, '{m61._CODE}', 'VCC_DIRECTOR', {_IN_NEW}")
    conn.execute(sa.text("DELETE FROM ams_roles WHERE code = 'DEAN'"))
    for code, name in _NEW:
        conn.execute(sa.text("INSERT INTO ams_roles (id, code, name, is_system, is_active, created_at, updated_at) "
                             "SELECT :id, :code, :name, TRUE, TRUE, now(), now() WHERE NOT EXISTS (SELECT 1 FROM ams_roles WHERE code = :existing_code)"),
                     {"id": str(uuid.uuid4()), "code": code, "name": name, "existing_code": code})
    op.add_column("ams_user_role_assignments", sa.Column("college_id", sa.dialects.postgresql.UUID(as_uuid=True), sa.ForeignKey("ams_colleges.id"), nullable=True))
    op.execute(f"ALTER TABLE ams_user_role_assignments ADD CONSTRAINT {_CHECK} CHECK ((role::text IN ({_IN_NEW})) = (college_id IS NOT NULL))")
    op.execute(f"CREATE UNIQUE INDEX {_UNIQUE} ON ams_user_role_assignments (college_id) WHERE college_id IS NOT NULL")


def downgrade() -> None:
    conn = op.get_bind()
    if n := _holders(conn, _NEW_CODES):
        raise RuntimeError(f"Refusing to downgrade: {n} account(s)/assignment(s) hold a Dean role. Reassign them first.")
    op.execute(f"DROP INDEX {_UNIQUE}")
    op.execute(f"ALTER TABLE ams_user_role_assignments DROP CONSTRAINT {_CHECK}")
    op.drop_column("ams_user_role_assignments", "college_id")
    m52, m61 = _rev("0052_sap_security_spine"), _rev("0061_sap_finance_role")
    for code in _NEW_CODES:
        conn.execute(sa.text("DELETE FROM ams_roles WHERE code = :c"), {"c": code})
    m61._rebuild_enum(conn, m52, m52._NEW_VALUES + (m61._CODE, "DEAN", "VCC_DIRECTOR"), f"{m52._SINGLE_HOLDER_ROLES}, '{m61._CODE}', 'DEAN', 'VCC_DIRECTOR'")
    conn.execute(sa.text("INSERT INTO ams_roles (id, code, name, is_system, is_active, created_at, updated_at) VALUES (:id, 'DEAN', 'Dean (UG)', TRUE, TRUE, now(), now())"),
                 {"id": str(uuid.uuid4())})
