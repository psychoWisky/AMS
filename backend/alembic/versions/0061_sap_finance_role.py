"""SAP Phase 4: the Finance & Accounts role (`SAP_FINANCE`)

Revision ID: 0061_sap_finance_role
Revises: 0060_sap_phase3_reconciliation
Create Date: 2026-11-27

1. `ams_user_role` gains the label `SAP_FINANCE` by rebuilding the type (create-cast-rename, as 0016/0030/0040/0047/0052 did; the two deferred
   exclusivity triggers are dropped and re-created around it).
2. `uq_user_role_assignment_single_holder` is recreated with `SAP_FINANCE` added: exactly the existing single-holder mechanism (0016, 0030,
   0040, 0047), so the DATABASE guarantees at most one Finance user, even under concurrent grants.
3. The SAP role-exclusivity check function (0052) is generalised: a user holding ANY SAP-exclusive role (`SAP_ADMIN`, `SAP_FINANCE`) holds
   no other role - legacy `ams_users.role` or any assignment - in either direction. The function and its triggers keep their names; the
   `SAP_ADMIN is exclusive` message is preserved and `SAP_FINANCE is exclusive` is added.
4. A role master row (`ams_roles`) for the new role, same idempotent pattern as 0049/0052.

Downgrade: refused while any account holds `SAP_FINANCE`; it then restores the 0052 function and rebuilds the type without the label.
"""
import importlib.util
import uuid
from pathlib import Path
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0061_sap_finance_role"
down_revision: Union[str, None] = "0060_sap_phase3_reconciliation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX = "uq_user_role_assignment_single_holder"
_CODE, _NAME = "SAP_FINANCE", "Finance & Accounts"

_GENERAL_CHECK_FN = """
CREATE OR REPLACE FUNCTION ams_sap_admin_exclusive_check(p_user uuid) RETURNS void
LANGUAGE plpgsql AS $fn$
DECLARE
    v_legacy    text;
    v_ex        text;
    v_has_ex    boolean;
    v_has_other boolean;
BEGIN
    -- Serialize concurrent validations for the same user (write-skew protection), exactly as in 0052.
    PERFORM pg_advisory_xact_lock(hashtextextended('ams_sap_admin_exclusive:' || p_user::text, 0));

    SELECT role::text INTO v_legacy FROM ams_users WHERE id = p_user;
    IF NOT FOUND THEN
        RETURN;
    END IF;

    FOREACH v_ex IN ARRAY ARRAY['SAP_ADMIN', 'SAP_FINANCE'] LOOP
        SELECT EXISTS (SELECT 1 FROM ams_user_role_assignments WHERE user_id = p_user AND role::text = v_ex),
               EXISTS (SELECT 1 FROM ams_user_role_assignments WHERE user_id = p_user AND role::text <> v_ex)
          INTO v_has_ex, v_has_other;
        IF v_legacy = v_ex OR v_has_ex THEN
            IF v_legacy <> v_ex OR v_has_other THEN
                RAISE EXCEPTION '% is exclusive: user % cannot hold % together with another role (legacy role: %, assignment: %, other assignment: %)',
                    v_ex, p_user, v_ex, v_legacy, v_has_ex, v_has_other
                    USING ERRCODE = 'check_violation',
                          CONSTRAINT = CASE WHEN v_ex = 'SAP_ADMIN' THEN 'ams_sap_admin_exclusive' ELSE 'ams_sap_finance_exclusive' END;
            END IF;
        END IF;
    END LOOP;
END
$fn$;
"""


def _rev(name: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _labels(conn) -> list:
    return list(conn.execute(sa.text(
        "SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid WHERE t.typname = 'ams_user_role' ORDER BY e.enumsortorder")).scalars().all())


def _index_def(conn, name: str) -> str:
    row = conn.execute(sa.text("SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = :n"), {"n": name}).scalar_one_or_none()
    if row is None:
        raise RuntimeError(f"Expected index {name} to exist, but it does not.")
    return row


def _rebuild_enum(conn, m52, values: tuple, single_holder_sql: str) -> None:
    """The create-cast-rename pattern of 0016/0030/0040/0047/0052. The two deferred exclusivity triggers are dropped first (a trigger's
    `UPDATE OF role` column list blocks ALTER COLUMN TYPE) and re-created afterwards; the single-holder index (whose predicate lists enum
    literals) is dropped and re-created; every other role index is verified identical afterwards."""
    captured = {n: _index_def(conn, n) for n in m52._OTHER_ROLE_INDEXES}
    op.execute(f"DROP TRIGGER {m52._TRIGGER_USER} ON ams_users")
    op.execute(f"DROP TRIGGER {m52._TRIGGER_ASSIGNMENT} ON ams_user_role_assignments")
    op.execute(f"DROP INDEX {_INDEX}")
    op.execute("CREATE TYPE ams_user_role_new AS ENUM (" + ", ".join(f"'{v}'" for v in values) + ")")
    for table, column in m52._COLUMNS:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE ams_user_role_new USING {column}::text::ams_user_role_new")
    op.execute("DROP TYPE ams_user_role")
    op.execute("ALTER TYPE ams_user_role_new RENAME TO ams_user_role")
    if _labels(conn) != list(values):
        raise RuntimeError(f"Post-migration verification failed: ams_user_role now contains {_labels(conn)}, expected {list(values)}.")
    op.execute(f"CREATE UNIQUE INDEX {_INDEX} ON ams_user_role_assignments (role) WHERE role IN ({single_holder_sql})")
    for name, before in captured.items():
        if _index_def(conn, name) != before:
            raise RuntimeError(f"Index {name} changed across the enum rebuild.")
    op.execute(f"CREATE CONSTRAINT TRIGGER {m52._TRIGGER_ASSIGNMENT} AFTER INSERT OR UPDATE OR DELETE ON ams_user_role_assignments "
               f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {m52._FN_ON_ASSIGNMENT}()")
    op.execute(f"CREATE CONSTRAINT TRIGGER {m52._TRIGGER_USER} AFTER INSERT OR UPDATE OF role OR DELETE ON ams_users "
               f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {m52._FN_ON_USER}()")


def upgrade() -> None:
    conn = op.get_bind()
    m52 = _rev("0052_sap_security_spine")
    current = _labels(conn)
    if current != list(m52._NEW_VALUES):
        raise RuntimeError(f"Refusing to proceed: ams_user_role is {current}, expected exactly {list(m52._NEW_VALUES)}.")
    _rebuild_enum(conn, m52, m52._NEW_VALUES + (_CODE,), f"{m52._SINGLE_HOLDER_ROLES}, '{_CODE}'")
    op.execute(_GENERAL_CHECK_FN)
    conn.execute(
        sa.text(
            "INSERT INTO ams_roles (id, code, name, is_system, is_active, created_at, updated_at) "
            "SELECT :id, :code, :name, TRUE, TRUE, now(), now() WHERE NOT EXISTS (SELECT 1 FROM ams_roles WHERE code = :existing_code)"
        ),
        {"id": str(uuid.uuid4()), "code": _CODE, "name": _NAME, "existing_code": _CODE},
    )


def downgrade() -> None:
    conn = op.get_bind()
    legacy = conn.execute(sa.text("SELECT count(*) FROM ams_users WHERE role::text = :c"), {"c": _CODE}).scalar_one()
    assigned = conn.execute(sa.text("SELECT count(*) FROM ams_user_role_assignments WHERE role::text = :c"), {"c": _CODE}).scalar_one()
    if legacy or assigned:
        raise RuntimeError(f"Refusing to downgrade: {legacy} user(s) have {_CODE} as their legacy role and {assigned} role assignment(s) are "
                           f"{_CODE}. Replace or remove those first - downgrading cannot guess what role they should hold instead.")
    m52 = _rev("0052_sap_security_spine")
    conn.execute(sa.text("DELETE FROM ams_roles WHERE code = :c"), {"c": _CODE})
    op.execute(m52._CREATE_CHECK_FN.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
    _rebuild_enum(conn, m52, m52._NEW_VALUES, m52._SINGLE_HOLDER_ROLES)
