"""SAP Phase 1 (Security Spine): SAP_ADMIN role, SAP session scope, role-exclusivity guard

Revision ID: 0052_sap_security_spine
Revises: 0051_roll_equiv_guard
Create Date: 2026-11-18

Semester Admission and Payment (SAP) — Phase 1, Checkpoint B. Database layer ONLY:
no application code uses any of this yet. Six independent changes, in dependency order:

1. **PostgreSQL enum rebuild** (`ams_user_role`): the 14 existing labels, in their existing
   order, plus `SAP_ADMIN` appended. The same create-cast-rename pattern as
   `0016`/`0026`/`0028`/`0030`/`0040`/`0047`. A rebuild (not `ALTER TYPE ... ADD VALUE`) is used
   deliberately: Alembic runs a whole `upgrade` in ONE transaction here (`env.py` does not set
   `transaction_per_migration`), and a value added by `ADD VALUE` cannot be used until its
   transaction commits — a rebuilt type has no such restriction. Only two columns use the type:
   `ams_users.role` and `ams_user_role_assignments.role`.

2. **Single-holder index preserved byte-for-byte.** `uq_user_role_assignment_single_holder` is a
   partial unique index whose predicate names enum literals, so it must be dropped before the
   rebuild and recreated afterwards. It is recreated with EXACTLY the predicate `0047` gave it
   (the 4 scoped Incharge roles, DPGS, VICE_CHANCELLOR, REGISTRAR, CONTROLLER_OF_EXAMINATION).
   `SAP_ADMIN` is deliberately NOT in it: multiple SAP administrators are permitted. The
   definition is captured before the drop and compared with `pg_get_indexdef` after the
   recreation; any difference aborts the migration. The other two role-assignment indexes
   (`uq_user_role_assignment`, `uq_user_role_assignment_global`) are rebuilt automatically by
   `ALTER COLUMN TYPE` and are verified the same way.

3. **`ams_roles` master row** for `SAP_ADMIN` (idempotent, same pattern as `0049`). Cosmetic
   master data only — it carries no authorization.

4. **`ams_refresh_tokens.scope`** — nullable `VARCHAR(20)` with
   `CHECK (scope IS NULL OR scope = 'sap')`. NULL means an ordinary AMS session (every existing
   row, and every row the AMS login creates); `'sap'` marks a session created by the SAP
   authentication endpoints (a later checkpoint).

5. **Role-exclusivity guard** (database level, the final backstop behind the application checks):
   if a user holds `SAP_ADMIN` in EITHER the legacy `ams_users.role` OR any
   `ams_user_role_assignments` row, then the legacy role is `SAP_ADMIN` and every assignment is
   `SAP_ADMIN`. Implemented as two `DEFERRABLE INITIALLY DEFERRED` constraint triggers, so they
   validate the FINAL state of the user at COMMIT (a single transaction may legitimately move
   through an intermediate state, e.g. replace the SAP_ADMIN assignment and the legacy role
   together):
     * on `ams_user_role_assignments`: AFTER INSERT OR UPDATE OR DELETE (validates NEW.user_id,
       and OLD.user_id when an assignment is moved to another user or deleted);
     * on `ams_users`: AFTER INSERT OR UPDATE OF role OR DELETE.
   Each check first takes a per-user transaction-scoped advisory lock
   (`pg_advisory_xact_lock`), so two concurrent transactions that each look consistent in
   isolation (write skew: one grants SAP_ADMIN, the other grants another role) cannot both
   commit — the second waits for the first, then sees its committed rows and is rejected. The
   check raises SQLSTATE 23514 (check_violation), which SQLAlchemy surfaces as `IntegrityError`.
   A user whose legacy role is SAP_ADMIN but who has no assignment row yet is allowed (the
   existing self-heal path creates the matching assignment on first use).
   The guard functions compare `role::text`, so they hold no dependency on the enum type and do
   not interfere with a later enum rebuild; the triggers' `UPDATE OF role` column list DOES
   block `ALTER COLUMN TYPE`, which is why the downgrade drops the triggers BEFORE rebuilding.

6. **Data.** No existing row is modified (`SAP_ADMIN` is a new label no row can hold yet). The
   only inserted row is the `ams_roles` master row.

Downgrade refuses (RuntimeError, nothing changed) if any user has `SAP_ADMIN` as a legacy role
or any assignment row has it. Otherwise it drops the triggers and guard functions, DELETES every
refresh-token row with a non-NULL scope (so an SAP session can never be reinterpreted as an
ordinary AMS session once the column is gone), drops the check constraint and column, removes
the seeded `ams_roles` row, and rebuilds the enum back to the 14 original labels with the
single-holder index recreated and re-verified.
"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0052_sap_security_spine'
down_revision: Union[str, None] = '0051_roll_equiv_guard'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OLD_VALUES = (
    'SUPER_ADMIN', 'VICE_CHANCELLOR', 'DPGS',
    'INCHARGE_ACADEMIC_CELL_PG_VETERINARY', 'INCHARGE_ACADEMIC_CELL_UG_VETERINARY',
    'INCHARGE_ACADEMIC_CELL_PG_FISHERY', 'INCHARGE_ACADEMIC_CELL_UG_FISHERY',
    'REGISTRAR', 'HOD', 'FACULTY', 'STUDENT', 'EXTERNAL_EXAMINER', 'LIBRARIAN', 'CONTROLLER_OF_EXAMINATION',
)
_NEW_VALUES = _OLD_VALUES + ('SAP_ADMIN',)

_COLUMNS = (
    ('ams_users', 'role'),
    ('ams_user_role_assignments', 'role'),
)

# Exactly the predicate migration 0047 gave the single-holder index. SAP_ADMIN is NOT a member.
_SINGLE_HOLDER_INDEX = 'uq_user_role_assignment_single_holder'
_SINGLE_HOLDER_ROLES = (
    "'INCHARGE_ACADEMIC_CELL_PG_VETERINARY', 'INCHARGE_ACADEMIC_CELL_UG_VETERINARY', "
    "'INCHARGE_ACADEMIC_CELL_PG_FISHERY', 'INCHARGE_ACADEMIC_CELL_UG_FISHERY', "
    "'DPGS', 'VICE_CHANCELLOR', 'REGISTRAR', 'CONTROLLER_OF_EXAMINATION'"
)
# Indexes on the assignments table that ALTER COLUMN TYPE rebuilds automatically.
_OTHER_ROLE_INDEXES = ('uq_user_role_assignment', 'uq_user_role_assignment_global')

_SEED_CODE = 'SAP_ADMIN'
_SEED_NAME = 'SAP Administrator'

_SCOPE_CHECK = 'ck_refresh_token_scope'
_TRIGGER_ASSIGNMENT = 'ams_trg_sap_admin_exclusive_assignment'
_TRIGGER_USER = 'ams_trg_sap_admin_exclusive_user'
_FN_CHECK = 'ams_sap_admin_exclusive_check'
_FN_ON_ASSIGNMENT = 'ams_sap_admin_exclusive_on_assignment'
_FN_ON_USER = 'ams_sap_admin_exclusive_on_user'


def _index_def(conn, name: str) -> str:
    row = conn.execute(sa.text(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = :n"
    ), {"n": name}).scalar_one_or_none()
    if row is None:
        raise RuntimeError(f"Expected index {name} to exist, but it does not.")
    return row


def _enum_labels(conn) -> list:
    return list(conn.execute(sa.text(
        "SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid "
        "WHERE t.typname = 'ams_user_role' ORDER BY e.enumsortorder"
    )).scalars().all())


def _rebuild_enum(conn, values: tuple) -> None:
    """Same create-cast-rename pattern as 0016/0030/0040/0047, with the single-holder index
    captured before the drop and verified identical after the recreation."""
    captured = {n: _index_def(conn, n) for n in (_SINGLE_HOLDER_INDEX, *_OTHER_ROLE_INDEXES)}

    op.execute(f"DROP INDEX {_SINGLE_HOLDER_INDEX}")
    op.execute("CREATE TYPE ams_user_role_new AS ENUM (" + ", ".join(f"'{v}'" for v in values) + ")")
    for table, column in _COLUMNS:
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN {column} TYPE ams_user_role_new "
            f"USING {column}::text::ams_user_role_new"
        )
    op.execute("DROP TYPE ams_user_role")
    op.execute("ALTER TYPE ams_user_role_new RENAME TO ams_user_role")

    final = _enum_labels(conn)
    if final != list(values):
        raise RuntimeError(f"Post-migration verification failed: ams_user_role now contains {final}, expected {list(values)}.")

    op.execute(
        f"CREATE UNIQUE INDEX {_SINGLE_HOLDER_INDEX} ON ams_user_role_assignments (role) "
        f"WHERE role IN ({_SINGLE_HOLDER_ROLES})"
    )
    for name, before in captured.items():
        after = _index_def(conn, name)
        if after != before:
            raise RuntimeError(
                f"Index {name} changed across the enum rebuild.\n  before: {before}\n  after:  {after}"
            )


_CREATE_CHECK_FN = f"""
CREATE FUNCTION {_FN_CHECK}(p_user uuid) RETURNS void
LANGUAGE plpgsql AS $fn$
DECLARE
    v_legacy    text;
    v_has_sap   boolean;
    v_has_other boolean;
BEGIN
    -- Serialize concurrent validations for the same user (write-skew protection): the second
    -- transaction waits here until the first commits, then sees its committed rows.
    PERFORM pg_advisory_xact_lock(hashtextextended('ams_sap_admin_exclusive:' || p_user::text, 0));

    SELECT role::text INTO v_legacy FROM ams_users WHERE id = p_user;
    IF NOT FOUND THEN
        RETURN;  -- the user no longer exists (deleted / cascaded): nothing to validate
    END IF;

    SELECT EXISTS (SELECT 1 FROM ams_user_role_assignments WHERE user_id = p_user AND role::text = 'SAP_ADMIN'),
           EXISTS (SELECT 1 FROM ams_user_role_assignments WHERE user_id = p_user AND role::text <> 'SAP_ADMIN')
      INTO v_has_sap, v_has_other;

    IF v_legacy = 'SAP_ADMIN' OR v_has_sap THEN
        IF v_legacy <> 'SAP_ADMIN' OR v_has_other THEN
            RAISE EXCEPTION 'SAP_ADMIN is exclusive: user % cannot hold SAP_ADMIN together with another role (legacy role: %, SAP_ADMIN assignment: %, other assignment: %)',
                p_user, v_legacy, v_has_sap, v_has_other
                USING ERRCODE = 'check_violation', CONSTRAINT = 'ams_sap_admin_exclusive';
        END IF;
    END IF;
END
$fn$;
"""

_CREATE_ASSIGNMENT_FN = f"""
CREATE FUNCTION {_FN_ON_ASSIGNMENT}() RETURNS trigger
LANGUAGE plpgsql AS $fn$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM {_FN_CHECK}(OLD.user_id);
    ELSE
        PERFORM {_FN_CHECK}(NEW.user_id);
        IF TG_OP = 'UPDATE' AND OLD.user_id IS DISTINCT FROM NEW.user_id THEN
            PERFORM {_FN_CHECK}(OLD.user_id);
        END IF;
    END IF;
    RETURN NULL;
END
$fn$;
"""

_CREATE_USER_FN = f"""
CREATE FUNCTION {_FN_ON_USER}() RETURNS trigger
LANGUAGE plpgsql AS $fn$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM {_FN_CHECK}(OLD.id);
    ELSE
        PERFORM {_FN_CHECK}(NEW.id);
    END IF;
    RETURN NULL;
END
$fn$;
"""


def upgrade() -> None:
    conn = op.get_bind()

    # Preflight: the migration is written against exactly the 0051 enum; refuse anything else.
    current = _enum_labels(conn)
    if current != list(_OLD_VALUES):
        raise RuntimeError(f"Refusing to proceed: ams_user_role is {current}, expected exactly {list(_OLD_VALUES)}.")

    # 1 + 2. Enum rebuild with the single-holder index preserved byte-for-byte.
    _rebuild_enum(conn, _NEW_VALUES)

    # 3. Role master row (idempotent; same pattern as 0049).
    conn.execute(
        sa.text(
            "INSERT INTO ams_roles (id, code, name, is_system, is_active, created_at, updated_at) "
            "SELECT :id, :code, :name, TRUE, TRUE, now(), now() "
            "WHERE NOT EXISTS (SELECT 1 FROM ams_roles WHERE code = :existing_code)"
        ),
        {"id": str(uuid.uuid4()), "code": _SEED_CODE, "name": _SEED_NAME, "existing_code": _SEED_CODE},
    )

    # 4. SAP session scope on refresh tokens (NULL = ordinary AMS session).
    op.add_column('ams_refresh_tokens', sa.Column('scope', sa.String(20), nullable=True))
    op.create_check_constraint(_SCOPE_CHECK, 'ams_refresh_tokens', "scope IS NULL OR scope = 'sap'")

    # 5. Role-exclusivity guard.
    op.execute(_CREATE_CHECK_FN)
    op.execute(_CREATE_ASSIGNMENT_FN)
    op.execute(_CREATE_USER_FN)
    op.execute(
        f"CREATE CONSTRAINT TRIGGER {_TRIGGER_ASSIGNMENT} "
        f"AFTER INSERT OR UPDATE OR DELETE ON ams_user_role_assignments "
        f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {_FN_ON_ASSIGNMENT}()"
    )
    op.execute(
        f"CREATE CONSTRAINT TRIGGER {_TRIGGER_USER} "
        f"AFTER INSERT OR UPDATE OF role OR DELETE ON ams_users "
        f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {_FN_ON_USER}()"
    )

    # Post-verification.
    n_trg = conn.execute(sa.text(
        "SELECT count(*) FROM pg_trigger WHERE tgname IN (:a, :b) AND tgdeferrable AND tginitdeferred"
    ), {"a": _TRIGGER_ASSIGNMENT, "b": _TRIGGER_USER}).scalar_one()
    if n_trg != 2:
        raise RuntimeError(f"Expected 2 deferred constraint triggers, found {n_trg}.")


def downgrade() -> None:
    conn = op.get_bind()

    # Refuse if anything holds SAP_ADMIN, in either the legacy column or an assignment row.
    legacy = conn.execute(sa.text("SELECT count(*) FROM ams_users WHERE role::text = 'SAP_ADMIN'")).scalar_one()
    assigned = conn.execute(sa.text("SELECT count(*) FROM ams_user_role_assignments WHERE role::text = 'SAP_ADMIN'")).scalar_one()
    if legacy or assigned:
        raise RuntimeError(
            f"Refusing to downgrade: {legacy} user(s) have SAP_ADMIN as their legacy role and {assigned} role "
            f"assignment(s) are SAP_ADMIN. Replace or remove those first — downgrading cannot guess what role "
            f"they should hold instead."
        )

    # Guard first: the user trigger's `UPDATE OF role` column list blocks ALTER COLUMN TYPE.
    op.execute(f"DROP TRIGGER {_TRIGGER_USER} ON ams_users")
    op.execute(f"DROP TRIGGER {_TRIGGER_ASSIGNMENT} ON ams_user_role_assignments")
    op.execute(f"DROP FUNCTION {_FN_ON_USER}()")
    op.execute(f"DROP FUNCTION {_FN_ON_ASSIGNMENT}()")
    op.execute(f"DROP FUNCTION {_FN_CHECK}(uuid)")

    # SAP sessions must not survive as ordinary AMS sessions once the scope column is gone.
    deleted = conn.execute(sa.text("DELETE FROM ams_refresh_tokens WHERE scope IS NOT NULL RETURNING id")).fetchall()
    print(f"0052 downgrade: deleted {len(deleted)} SAP-scoped refresh-token row(s).")
    op.drop_constraint(_SCOPE_CHECK, 'ams_refresh_tokens', type_='check')
    op.drop_column('ams_refresh_tokens', 'scope')

    conn.execute(sa.text("DELETE FROM ams_roles WHERE code = :c"), {"c": _SEED_CODE})

    _rebuild_enum(conn, _OLD_VALUES)
