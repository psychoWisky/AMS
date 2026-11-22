"""SAP Phase 2 pre-commit corrections: environment marker, structure/term invariant, expiry transition

Revision ID: 0059_sap_phase2_hardening
Revises: 0058_sap_integrity_triggers
Create Date: 2026-11-21

Three database-level corrections (0053-0058 are left exactly as audited; this revision supersedes three of their functions):

1. `ams_sap_environment` — a single-row, database-resident environment marker. A trigger cannot know the application's environment, and a
   connection startup parameter / `SET` value is application-supplied (a pooler may drop it, any session may set it), so the simulated-payment
   guard no longer reads `sap.environment`. `sap_env_allows_simulator()` is true ONLY when the marker says development/test; a missing,
   pilot, production, staging… marker refuses simulated payments (fail closed). The marker is written here from the normalised ENVIRONMENT
   in effect when the migration runs (a missing/invalid ENVIRONMENT aborts the migration) and is protected by a trigger: it changes only in a
   transaction that sets `sap.allow_env_change = 'on'` (an explicit operator action). The application also refuses to start when the marker
   disagrees with its own ENVIRONMENT. LIMITATION: a privileged role that can UPDATE and set that flag can still change it.
2. `sap_admission_guard` (replaced): an admission's target term must belong to the student's programme structure
   (`window.target_term.structure_id = profile.structure_id`), so a student bound to structure v1 can never hold an admission for a v2 term.
3. `sap_payment_guard` (replaced): simulated-payment check via the marker, and a new allowed transition `created -> expired`
   (an abandoned payment that never reached the gateway can expire). `sap_confirmation_check` (replaced): marker-based simulated check.

Downgrade restores the 0058 definitions of the three functions (loaded from the 0058 revision file) and drops the marker.
"""
import importlib.util
import re
from pathlib import Path
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0059_sap_phase2_hardening"
down_revision: Union[str, None] = "0058_sap_integrity_triggers"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_ENV_VALUES = "'development','test','testing','staging','pilot','production'"
_REPLACED = ("sap_admission_guard", "sap_payment_guard", "sap_confirmation_check")


def _0058_functions() -> dict:
    spec = importlib.util.spec_from_file_location("sap_rev_0058", Path(__file__).with_name("0058_sap_integrity_triggers.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return {re.match(r"CREATE OR REPLACE FUNCTION (\w+)", f).group(1): f for f in mod._FUNCTIONS}


def _must_replace(sql: str, old: str, new: str) -> str:
    assert sql.count(old) == 1, f"0058 function text changed unexpectedly (expected exactly one occurrence of: {old[:70]!r})"
    return sql.replace(old, new)


def _new_functions() -> dict:
    f = _0058_functions()
    guard = _must_replace(
        f["sap_admission_guard"],
        "    RETURN NEW;\n  END IF;\n  IF NEW.student_id IS DISTINCT FROM OLD.student_id",
        "    IF (SELECT structure_id FROM ams_sap_programme_terms WHERE id = NEW.target_term_id) IS DISTINCT FROM p.structure_id THEN\n"
        "      RAISE EXCEPTION 'SAP integrity: the target term must belong to the student''s programme structure' USING ERRCODE = '23000';\n"
        "    END IF;\n"
        "    RETURN NEW;\n  END IF;\n  IF NEW.student_id IS DISTINCT FROM OLD.student_id")
    pay = _must_replace(
        f["sap_payment_guard"],
        "NEW.is_simulated AND COALESCE(current_setting('sap.environment', true), '') = 'production'", "NEW.is_simulated AND NOT sap_env_allows_simulator()")
    pay = _must_replace(pay, "'created>initiated', 'created>cancelled', 'created>failed',", "'created>initiated', 'created>cancelled', 'created>failed', 'created>expired',")
    conf = _must_replace(
        f["sap_confirmation_check"],
        "pay.is_simulated AND COALESCE(current_setting('sap.environment', true), '') = 'production'", "pay.is_simulated AND NOT sap_env_allows_simulator()")
    return {"sap_admission_guard": guard, "sap_payment_guard": pay, "sap_confirmation_check": conf}


def upgrade() -> None:
    from app.core.config import ENVIRONMENTS, settings          # raises if ENVIRONMENT is missing/invalid: the migration refuses to run
    env = settings.ENVIRONMENT
    assert env in ENVIRONMENTS
    conn = op.get_bind()

    conn.exec_driver_sql("CREATE OR REPLACE FUNCTION sap_environment_guard() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                         "IF COALESCE(current_setting('sap.allow_env_change', true), '') = 'on' THEN IF TG_LEVEL = 'STATEMENT' THEN RETURN NULL; END IF; IF TG_OP = 'DELETE' THEN RETURN OLD; END IF; RETURN NEW; END IF; "
                         "RAISE EXCEPTION 'SAP integrity: the database environment marker changes only through an explicit operator transaction' USING ERRCODE = '23000'; "
                         "END $$")
    op.create_table(
        "ams_sap_environment",
        sa.Column("singleton", sa.Boolean, primary_key=True, server_default=sa.true()),
        sa.Column("value", sa.String(20), nullable=False),
        sa.Column("set_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("singleton", name="ck_sap_environment_singleton"),
        sa.CheckConstraint(f"value IN ({_ENV_VALUES})", name="ck_sap_environment_value"),
    )
    conn.exec_driver_sql(f"INSERT INTO ams_sap_environment (singleton, value) VALUES (true, '{env}')")      # before the protecting trigger exists
    conn.exec_driver_sql("CREATE TRIGGER trg_ams_sap_environment_guard BEFORE INSERT OR UPDATE OR DELETE ON ams_sap_environment FOR EACH ROW EXECUTE FUNCTION sap_environment_guard()")
    conn.exec_driver_sql("CREATE TRIGGER trg_ams_sap_environment_no_truncate BEFORE TRUNCATE ON ams_sap_environment FOR EACH STATEMENT EXECUTE FUNCTION sap_environment_guard()")
    conn.exec_driver_sql("CREATE OR REPLACE FUNCTION sap_env_allows_simulator() RETURNS boolean LANGUAGE sql STABLE AS "
                         "$$ SELECT EXISTS (SELECT 1 FROM ams_sap_environment WHERE singleton AND value IN ('development', 'test')) $$")
    for sql in _new_functions().values():
        conn.exec_driver_sql(sql)


def downgrade() -> None:
    conn = op.get_bind()
    old = _0058_functions()
    for name in _REPLACED:
        conn.exec_driver_sql(old[name])
    conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_ams_sap_environment_guard ON ams_sap_environment")
    conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_ams_sap_environment_no_truncate ON ams_sap_environment")
    op.drop_table("ams_sap_environment")
    conn.exec_driver_sql("DROP FUNCTION IF EXISTS sap_env_allows_simulator()")
    conn.exec_driver_sql("DROP FUNCTION IF EXISTS sap_environment_guard()")
