"""SAP Phase 2 migrations 0053-0059: upgrade from 0052, downgrade on empty tables, upgrade again, constraint/trigger inventory,
schema parity with the models, and REFUSAL to downgrade over populated financial/academic data.

Runs against a DEDICATED DISPOSABLE database (cloned from the local development schema by tests/sap_harness.py, loopback verified, dropped
at the end) via `python -m alembic` — never against the development database itself. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_migrations_phase2"""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
import os
import socket
import subprocess
import sys
from urllib.parse import urlparse

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings
from app.db.base import Base

BASE = "0052_sap_security_spine"
HEAD = H.alembic_head()                    # the real head: later, non-SAP migrations may follow the last SAP revision (0065)


def alembic(*args, **env) -> subprocess.CompletedProcess:
    e = {**os.environ, "SMTP_USER": "", "SMTP_PASSWORD": "", **env}
    return subprocess.run([sys.executable, "-m", "alembic", *args], capture_output=True, text=True, env=e, timeout=600)


async def rev() -> str:
    return await H.scalar("select version_num from alembic_version")


async def inventory() -> dict:
    return {
        "tables": await H.scalar("select count(*) from pg_tables where tablename like 'ams_sap_%'"),
        "triggers": await H.scalar("select count(*) from pg_trigger t join pg_class c on c.oid = t.tgrelid where c.relname like 'ams_sap_%' and not t.tgisinternal"),
        "functions": await H.scalar("select count(*) from pg_proc where proname like 'sap\\_%'"),
    }


async def t_loopback_database_and_clean_precondition():
    u = urlparse(settings.DATABASE_URL)
    assert u.path.lstrip("/") == H.TEST_DB and H.TEST_DB.startswith("ams_sap_test_") and u.path.lstrip("/") != "ams_db", "must run on the disposable database"
    assert os.environ["DATABASE_URL"] == settings.DATABASE_URL, "alembic subprocesses must inherit the disposable URL"
    assert all(a[4][0] in ("127.0.0.1", "::1") for a in socket.getaddrinfo(u.hostname, u.port)), "not a loopback database"
    assert await rev() == HEAD
    inv = await inventory()
    assert inv["tables"] == 38 and inv["functions"] == 28 and inv["triggers"] >= 50, inv
    assert await H.scalar("select sum(c) from (select count(*) c from ams_sap_payments union all select count(*) from ams_sap_semester_admissions union all select count(*) from ams_sap_student_profiles) x") == 0, "SAP tables must be empty for the empty-schema downgrade"


async def t_downgrade_to_0052_then_upgrade_again():
    users = await H.scalar("select count(*) from ams_users")
    r = alembic("downgrade", BASE)
    assert r.returncode == 0, r.stderr[-500:]
    assert await rev() == BASE and await inventory() == {"tables": 0, "triggers": 0, "functions": 0}
    assert await H.scalar("select count(*) from ams_users") == users, "AMS data untouched"
    assert await H.scalar("select count(*) from information_schema.columns where table_name = 'ams_refresh_tokens' and column_name = 'scope'") == 1, "Phase 1 objects intact"
    r = alembic("upgrade", HEAD)
    assert r.returncode == 0, r.stderr[-500:]
    assert await rev() == HEAD
    inv = await inventory()
    assert inv["tables"] == 38 and inv["functions"] == 28 and inv["triggers"] >= 50, inv


async def t_0059_downgrade_and_upgrade_roundtrip():
    r = alembic("downgrade", "0058_sap_integrity_triggers")
    assert r.returncode == 0, r.stderr[-500:]
    assert await rev() == "0058_sap_integrity_triggers"
    assert await H.scalar("select count(*) from pg_tables where tablename = 'ams_sap_environment'") == 0
    assert await H.scalar("select count(*) from pg_proc where proname in ('sap_env_allows_simulator', 'sap_environment_guard')") == 0
    assert "sap.environment" in await H.scalar("select prosrc from pg_proc where proname = 'sap_payment_guard'"), "0058 guard text restored"
    r = alembic("upgrade", HEAD)
    assert r.returncode == 0, r.stderr[-500:]
    assert await rev() == HEAD
    assert await H.scalar("select value from ams_sap_environment") == settings.ENVIRONMENT, "the marker records the environment the migration ran in"
    assert "sap_env_allows_simulator" in await H.scalar("select prosrc from pg_proc where proname = 'sap_payment_guard'")
    # the migration refuses to run with an invalid environment (fail closed) — checked in a subprocess so this process is unaffected
    r = alembic("downgrade", "0058_sap_integrity_triggers")
    assert r.returncode == 0
    r = alembic("upgrade", HEAD, ENVIRONMENT="bogus")
    assert r.returncode != 0 and await rev() == "0058_sap_integrity_triggers", (r.stderr or r.stdout)[-300:]
    r = alembic("upgrade", HEAD)
    assert r.returncode == 0 and await rev() == HEAD


async def t_schema_matches_models():
    def inc(obj, name, type_, reflected, compare_to):
        t = getattr(obj, "table", None)
        return str(name if type_ == "table" else (t.name if t is not None else "")).startswith("ams_sap_")

    def run(conn):
        return compare_metadata(MigrationContext.configure(conn, opts={"include_object": inc, "compare_type": True}), Base.metadata)

    eng = create_async_engine(settings.DATABASE_URL)
    async with eng.connect() as c:
        diffs = await c.run_sync(run)
    await eng.dispose()
    assert diffs == [], diffs[:5]


async def t_constraints_and_triggers_exist():
    expect_triggers = ["trg_ams_sap_payments_guard", "trg_ams_sap_semester_admissions_guard", "trg_ams_sap_student_progression_guard", "trg_ams_sap_student_profiles_guard",
                       "trg_ams_sap_files_append_only", "trg_ams_sap_payment_events_guard", "trg_ams_sap_payments_confirmed", "trg_ams_sap_confirmations_check",
                       "trg_ams_sap_fee_obligation_lines_no_truncate"]
    for t in expect_triggers:
        assert await H.scalar("select count(*) from pg_trigger where tgname = :t", t=t) == 1, t
    for ix in ("uq_sap_progression_one_current", "uq_sap_payment_one_open", "uq_sap_payment_gateway_txn", "uq_sap_obligation_one_per_admission",
               "uq_sap_admission_active_target", "uq_sap_structure_one_active", "uq_sap_fee_structure_one_active", "uq_sap_template_one_active", "uq_sap_clearance_one_reopen"):
        assert await H.scalar("select count(*) from pg_indexes where indexname = :i", i=ix) == 1, ix
    # every SAP foreign key is RESTRICT/NO ACTION except the draft-only child tables
    cascades = [r[0] for r in (await H.sql("""select conrelid::regclass::text from pg_constraint where contype = 'f' and confdeltype = 'c'
        and conrelid::regclass::text like 'ams_sap_%'""")).all()]
    assert sorted(cascades) == ["ams_sap_fee_structure_lines", "ams_sap_programme_terms"], cascades
    assert await H.scalar("select count(*) from pg_constraint where contype = 'f' and confdeltype = 'n' and conrelid::regclass::text like 'ams_sap_%'") == 0, "no SET NULL (history is never rewritten)"


async def t_downgrade_is_refused_over_populated_financial_data():
    await H.setup_world()
    sc = await H.scenario("mig")
    await H.to_payable(sc)
    p = (await H.start_offline(sc)).json()
    assert p["status"] == "awaiting_evidence"
    r = alembic("downgrade", "0056_sap_fee_obligations")
    assert r.returncode != 0 and "Refusing to downgrade: ams_sap_payment" in (r.stdout + r.stderr), (r.stdout + r.stderr)[-600:]
    assert await rev() == HEAD, "the failed downgrade was rolled back as a whole"
    inv = await inventory()
    assert inv["tables"] == 38 and inv["triggers"] >= 49, "tables and the integrity triggers are still in place"
    r = alembic("downgrade", "0053_sap_academic_foundations")
    assert r.returncode != 0 and await rev() == HEAD
    r = alembic("downgrade", BASE)
    assert r.returncode != 0 and await rev() == HEAD and "Refusing to downgrade" in (r.stdout + r.stderr)
    # the guard never fires on the environment override name being absent; it is the ONLY bypass and is not set here
    assert os.environ.get("SAP_ALLOW_DESTRUCTIVE_DOWNGRADE") != "1"


async def t_purge_guard_is_the_only_delete_bypass():
    sc = await H.scenario("mig2")
    await H.to_payable(sc)
    cid = await H.case_id(sc)
    try:
        async with H.AsyncSessionLocal() as db:
            await db.execute(H.text("delete from ams_sap_clearance_reviews where submission_id in (select id from ams_sap_clearance_submissions where case_id = :c)"), {"c": cid})
            await db.commit()
    except Exception as e:  # noqa: BLE001
        assert "append-only" in str(e)
    else:
        raise AssertionError("delete without the purge setting succeeded")
    async with H.AsyncSessionLocal() as db:                       # the explicit, transaction-local maintenance bypass (used by cleanup/teardown only)
        await db.execute(H.text("select set_config('sap.allow_purge', 'on', true)"))
        n = (await db.execute(H.text("delete from ams_sap_clearance_reviews where submission_id in (select id from ams_sap_clearance_submissions where case_id = :c)"), {"c": cid})).rowcount
        await db.rollback()
    assert n == 1
    async with H.AsyncSessionLocal() as db:                       # it is transaction-local and never allows UPDATE
        await db.execute(H.text("select set_config('sap.allow_purge', 'on', true)"))
        try:
            await db.execute(H.text("update ams_sap_clearance_reviews set remark = 'x' where submission_id in (select id from ams_sap_clearance_submissions where case_id = :c)"), {"c": cid})
            await db.commit()
        except Exception as e:  # noqa: BLE001
            assert "append-only" in str(e)
        else:
            raise AssertionError("the purge setting must never allow an UPDATE")
    grep = subprocess.run(["git", "grep", "-n", "allow_purge", "--", "app"], capture_output=True, text=True, cwd=os.path.dirname(os.path.dirname(__file__)))
    assert grep.stdout.strip() == "" or "app/" not in grep.stdout.replace("app/db", ""), "application code never sets the purge bypass"


TESTS = [
    ("precondition: disposable loopback database at the current head with empty SAP tables", t_loopback_database_and_clean_precondition),
    ("downgrade to 0052 on empty tables, then upgrade again", t_downgrade_to_0052_then_upgrade_again),
    ("0059 downgrade/upgrade round trip; refuses an invalid environment", t_0059_downgrade_and_upgrade_roundtrip),
    ("migrated schema matches the models exactly", t_schema_matches_models),
    ("constraints, partial indexes, triggers and FK policies in place", t_constraints_and_triggers_exist),
    ("downgrade is REFUSED over populated financial/academic data and rolls back", t_downgrade_is_refused_over_populated_financial_data),
    ("the purge setting is the only delete bypass and never allows updates", t_purge_guard_is_the_only_delete_bypass),
]

if __name__ == "__main__":
    entry("SAP Phase 2 migrations", TESTS, world=False)
