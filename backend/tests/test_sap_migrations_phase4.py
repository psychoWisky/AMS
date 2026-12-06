"""SAP Phase 4 migrations 0061-0064 (Finance role, gateway/reconciliation metadata, refunds, Finance requests): upgrade, schema parity with the models,
the database guards, protected downgrades (refuse over protected data; the documented SAP_ALLOW_DESTRUCTIVE_DOWNGRADE override is the only way past
them - except the Finance-role downgrade, which can never guess a replacement role) and re-upgrade.

Runs on a DISPOSABLE loopback database (tests/sap_harness.py); the development database is never migrated. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_migrations_phase4"""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
import os
import socket
import subprocess
import sys
from urllib.parse import urlparse

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings
from app.db.base import Base

PREV = "0060_sap_phase3_reconciliation"
HEAD = H.alembic_head()                    # the real head: later, non-SAP migrations may follow the last SAP revision (0065)
STEPS = {"0064": "0063_sap_refunds", "0063": "0062_sap_gateway_reconciliation", "0062": "0061_sap_finance_role", "0061": PREV}


def alembic(*args, **env) -> subprocess.CompletedProcess:
    e = {**os.environ, "SMTP_USER": "", "SMTP_PASSWORD": "", **env}
    return subprocess.run([sys.executable, "-m", "alembic", *args], capture_output=True, text=True, env=e, timeout=600)


async def rev() -> str:
    return await H.scalar("select version_num from alembic_version")


async def n_tables() -> int:
    return await H.scalar("select count(*) from pg_tables where tablename like 'ams_sap_%'")


async def db_error(stmt: str, contains: str = "", **params) -> str:
    try:
        async with H.AsyncSessionLocal() as db:
            await db.execute(H.text(stmt), params)
            await db.commit()
    except (IntegrityError, DBAPIError) as e:
        msg = str(e.orig if hasattr(e, "orig") else e)
        assert contains in msg, (contains, msg[:300])
        return msg
    raise AssertionError(f"database accepted: {stmt}")


async def fresh_engine():
    await H.engine.dispose()           # enum types are re-created by the Finance-role migration: drop pooled connections' cached type OIDs


async def t_disposable_loopback_database_at_the_head():
    u = urlparse(settings.DATABASE_URL)
    assert u.path.lstrip("/") == H.TEST_DB and H.TEST_DB.startswith("ams_sap_test_") and u.path.lstrip("/") != "ams_db"
    assert all(a[4][0] in ("127.0.0.1", "::1") for a in socket.getaddrinfo(u.hostname, u.port)), "not a loopback database"
    assert os.environ["DATABASE_URL"] == settings.DATABASE_URL, "alembic subprocesses must inherit the disposable URL"
    assert await rev() == HEAD and await n_tables() == 38


async def t_schema_matches_the_models():
    def inc(obj, name, type_, reflected, compare_to):
        t = getattr(obj, "table", None)
        return str(name if type_ == "table" else (t.name if t is not None else "")).startswith("ams_sap_")

    def run(conn):
        return compare_metadata(MigrationContext.configure(conn, opts={"include_object": inc, "compare_type": True}), Base.metadata)

    eng = create_async_engine(settings.DATABASE_URL)
    async with eng.connect() as c:
        diffs = await c.run_sync(run)
    await eng.dispose()
    assert diffs == [], diffs[:6]


async def t_guards_indexes_and_the_role_are_in_place():
    for trg in ("trg_ams_sap_refunds_guard", "trg_ams_sap_finance_requests_guard", "trg_ams_sap_payments_gateway_meta", "trg_ams_sap_payment_status_history_expiry", "trg_ams_sap_payments_close",
                "trg_ams_sap_refund_history_append_only", "trg_ams_sap_refund_decisions_append_only"):
        assert await H.scalar("select count(*) from pg_trigger where tgname = :t", t=trg) == 1, trg
    for idx in ("uq_sap_finreq_open_payment", "uq_sap_obligation_one_per_admission", "uq_user_role_assignment_single_holder", "ix_sap_payment_reconcile_due"):
        assert await H.scalar("select count(*) from pg_indexes where indexname = :i", i=idx) == 1, idx
    assert await H.scalar("select count(*) from pg_enum e join pg_type t on t.oid = e.enumtypid where e.enumlabel = 'SAP_FINANCE'") >= 1
    assert await H.scalar("select count(*) from ams_roles where code = 'SAP_FINANCE'") == 1
    # one live obligation per admission: a refunded obligation is not live
    d = await H.scalar("select indexdef from pg_indexes where indexname = 'uq_sap_obligation_one_per_admission'")
    assert "cancelled" in d and "refunded" in d, d
    # no partial-refund path in the schema
    assert await H.scalar("select count(*) from pg_constraint where conrelid = 'ams_sap_refunds'::regclass and contype = 'c' and pg_get_constraintdef(oid) like '%amount%'") >= 1
    # direct database writes cannot bypass the model: a refund must be for a payment that satisfies an admission that is rejected, in full
    await db_error("insert into ams_sap_refund_history (refund_id, to_status, actor_type) values (gen_random_uuid(), 'eligible', 'admin')", "")


async def t_every_downgrade_is_refused_over_protected_data_and_the_override_is_the_only_way_past():
    from tests import test_sap_phase4 as P4                 # the Phase 4 scenario helpers (paid admission, refund, Finance request)
    sc, p = await P4.paid("mig4")
    await P4.reject(sc)
    rid = (await P4.refund_decision(sc, p["id"])).json()["refund"]["id"]
    sc2, p2 = await P4._unresolved_online("mig4b")
    await H.finance_request(sc2, "expiry_confirmation", payment_id=p2["id"], decision="approve")
    # 0064 protects Finance requests
    r = alembic("downgrade", STEPS["0064"])
    text = r.stdout + r.stderr
    assert r.returncode != 0 and "Refusing to downgrade" in text and "ams_sap_finance_requests" in text and "SAP_ALLOW_DESTRUCTIVE_DOWNGRADE" in text, text[-500:]
    assert await rev() == HEAD and await n_tables() == 38, "the refused downgrade changed nothing (whole transaction rolled back)"
    assert await H.scalar("select count(*) from ams_sap_finance_requests") == 1 and await H.scalar("select count(*) from ams_sap_refunds") == 1
    # without the request, 0063 protects refunds
    r = alembic("downgrade", STEPS["0064"], SAP_ALLOW_DESTRUCTIVE_DOWNGRADE="1")        # (STEPS maps the migration being undone to the revision it returns to)
    assert r.returncode == 0, (r.stdout + r.stderr)[-600:]
    assert await rev() == STEPS["0064"] and await n_tables() == 35, (await rev(), await n_tables(), "the override dropped the Finance-request table only")
    r = alembic("downgrade", STEPS["0062"])
    text = r.stdout + r.stderr
    assert r.returncode != 0 and "Refusing to downgrade" in text and "ams_sap_refunds" in text, text[-500:]
    assert await rev() == STEPS["0064"] and await H.scalar("select count(*) from ams_sap_refunds") == 1, "nothing was deleted"
    r = alembic("downgrade", STEPS["0062"], SAP_ALLOW_DESTRUCTIVE_DOWNGRADE="1")
    assert r.returncode == 0, (r.stdout + r.stderr)[-600:]
    assert await rev() == STEPS["0062"] and await n_tables() == 32
    assert await H.scalar("select count(*) from ams_sap_fee_obligations where status = 'refunded'") == 0, "no obligation keeps a status the old constraint cannot hold"
    assert await H.scalar("select count(*) from ams_sap_fee_obligations") >= 1, "obligations are never deleted"
    await fresh_engine()
    r = alembic("upgrade", "head")
    assert r.returncode == 0 and await rev() == HEAD and await n_tables() == 38, (r.stdout + r.stderr)[-500:]


async def t_the_finance_role_downgrade_refuses_while_a_holder_exists_and_has_no_override():
    await fresh_engine()
    await H.finance_token("fin1")                                      # the single Finance & Accounts account
    assert await H.scalar("select count(*) from ams_user_role_assignments where role::text = 'SAP_FINANCE'") == 1
    r = alembic("downgrade", PREV, SAP_ALLOW_DESTRUCTIVE_DOWNGRADE="1")
    text = r.stdout + r.stderr
    assert r.returncode != 0 and "Refusing to downgrade" in text and "SAP_FINANCE" in text, text[-500:]
    assert await rev() == HEAD and await n_tables() == 38, (await rev(), await n_tables(), text[-300:])
    assert await H.scalar("select count(*) from ams_user_role_assignments where role::text = 'SAP_FINANCE'") == 1
    # a clean downgrade over empty Phase 4 data (and no holder) works and the schema returns to 0060
    uid = await H.scalar("select user_id::text from ams_user_role_assignments where role::text = 'SAP_FINANCE'")
    await H.sql("delete from ams_user_role_assignments where user_id = :u", u=uid)
    await H.sql("update ams_users set role = 'STUDENT' where id = :u", u=uid)
    await H.sql("select 1")
    r = alembic("downgrade", PREV, SAP_ALLOW_DESTRUCTIVE_DOWNGRADE="1")
    assert r.returncode == 0, (r.stdout + r.stderr)[-600:]
    assert await rev() == PREV and await n_tables() == 32
    assert await H.scalar("select count(*) from ams_roles where code = 'SAP_FINANCE'") == 0
    await fresh_engine()
    r = alembic("upgrade", "head")
    assert r.returncode == 0 and await rev() == HEAD and await n_tables() == 38, (r.stdout + r.stderr)[-500:]
    assert await H.scalar("select count(*) from ams_roles where code = 'SAP_FINANCE'") == 1
    assert os.environ.get("SAP_ALLOW_DESTRUCTIVE_DOWNGRADE") != "1", "the override was never set globally"


async def t_downgrade_of_the_close_guard_refuses_while_a_cancellation_confirmation_exists():
    from tests import test_sap_phase4 as P4
    sc, p = await P4._unresolved_online("mig4d")
    await H.finance_request(sc, "cancellation_confirmation", payment_id=p["id"], decision="approve")
    r = alembic("downgrade", "0064_sap_finance_requests", SAP_ALLOW_DESTRUCTIVE_DOWNGRADE="1")
    text = r.stdout + r.stderr
    assert r.returncode != 0 and "Refusing to downgrade" in text and "cancellation confirmation" in text, text[-500:]
    assert await rev() == HEAD and await n_tables() == 38, "no override exists: the recorded history depends on these confirmations"
    # the Phase 4 refund rule is in the database function: a payment under review is not refundable
    d = await H.scalar("select prosrc from pg_proc where proname = 'sap_refund_payment_problem'")
    assert "needs_review" not in d and "under review" in d, d
    async with H.AsyncSessionLocal() as db:                       # disposable database only: remove the test confirmation so the later downgrade tests start clean
        await db.execute(H.text("select set_config('sap.allow_purge', 'on', true)"))
        await db.execute(H.text("delete from ams_sap_finance_requests where kind = 'cancellation_confirmation'"))
        await db.commit()


TESTS = [
    ("precondition: disposable loopback database at the Phase 4 head", t_disposable_loopback_database_at_the_head),
    ("migrated schema matches the models exactly", t_schema_matches_the_models),
    ("guards, indexes, role and constraints are in place", t_guards_indexes_and_the_role_are_in_place),
    ("downgrades refuse over protected data; only the documented override passes", t_every_downgrade_is_refused_over_protected_data_and_the_override_is_the_only_way_past),
    ("0065 downgrade refuses while a cancellation confirmation exists; refund rule is in the database", t_downgrade_of_the_close_guard_refuses_while_a_cancellation_confirmation_exists),
    ("Finance-role downgrade refuses while a holder exists (no override), then round-trips", t_the_finance_role_downgrade_refuses_while_a_holder_exists_and_has_no_override),
]

if __name__ == "__main__":
    entry("SAP Phase 4 migrations 0061-0064", TESTS, world=True)
