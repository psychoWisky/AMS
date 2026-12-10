"""UG expansion: the Dean (UG) and Director, Veterinary Clinical Complex roles (`DEAN`, `VCC_DIRECTOR`)

Revision ID: 0083_ug_roles
Revises: 0082_eval_appointment_no
Create Date: 2026-12-10

1. `ams_user_role` gains `DEAN` and `VCC_DIRECTOR` by the create-cast-rename rebuild of 0016/0030/0040/0047/0052/0061 (the deferred SAP exclusivity triggers are
   dropped and re-created around it; the other role indexes are verified unchanged). Reuses 0061's `_rebuild_enum` so the pattern is not duplicated.
2. Both are SINGLE-HOLDER: `uq_user_role_assignment_single_holder` is recreated with the two labels added (the database guarantees one Dean and one Director).
3. Role master rows (`ams_roles`), idempotent as 0049/0052/0061.

Downgrade: refused while any account holds either role; then rebuilds the type and the index exactly as 0061 left them.
"""
import importlib.util
import uuid
from pathlib import Path
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0083_ug_roles"
down_revision: Union[str, None] = "0082_eval_appointment_no"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NEW = (("DEAN", "Dean (UG)"), ("VCC_DIRECTOR", "Director, Veterinary Clinical Complex"))


def _rev(name: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _base():
    m52, m61 = _rev("0052_sap_security_spine"), _rev("0061_sap_finance_role")
    values = m52._NEW_VALUES + (m61._CODE,)
    single = f"{m52._SINGLE_HOLDER_ROLES}, '{m61._CODE}'"
    return m52, m61, values, single


def upgrade() -> None:
    conn = op.get_bind()
    m52, m61, values, single = _base()
    current = m61._labels(conn)
    if current != list(values):
        raise RuntimeError(f"Refusing to proceed: ams_user_role is {current}, expected exactly {list(values)}.")
    codes = tuple(c for c, _ in _NEW)
    m61._rebuild_enum(conn, m52, values + codes, single + ", " + ", ".join(f"'{c}'" for c in codes))
    for code, name in _NEW:
        conn.execute(sa.text("INSERT INTO ams_roles (id, code, name, is_system, is_active, created_at, updated_at) "
                             "SELECT :id, :code, :name, TRUE, TRUE, now(), now() WHERE NOT EXISTS (SELECT 1 FROM ams_roles WHERE code = :existing_code)"),
                     {"id": str(uuid.uuid4()), "code": code, "name": name, "existing_code": code})


def downgrade() -> None:
    conn = op.get_bind()
    for code, _ in _NEW:
        n = conn.execute(sa.text("SELECT (SELECT count(*) FROM ams_users WHERE role::text = :c) + (SELECT count(*) FROM ams_user_role_assignments WHERE role::text = :c)"),
                         {"c": code}).scalar_one()
        if n:
            raise RuntimeError(f"Refusing to downgrade: {n} account(s)/assignment(s) hold {code}. Reassign them first.")
    m52, m61, values, single = _base()
    for code, _ in _NEW:
        conn.execute(sa.text("DELETE FROM ams_roles WHERE code = :c"), {"c": code})
    m61._rebuild_enum(conn, m52, values, single)
