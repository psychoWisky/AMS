"""SAP Phase 3 migration 0060: upgrade from 0059, downgrade, upgrade again, schema parity with the models, the new integrity guards (proved with
DIRECT database writes, bypassing the application), and REFUSAL to downgrade over every protected Phase 3 record (and the documented override).

Runs against a DEDICATED DISPOSABLE database (cloned from the local development schema by tests/sap_harness.py, loopback verified, dropped at
the end) via `python -m alembic` - never against the development database itself. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_migrations_phase3"""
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

PREV = "0059_sap_phase2_hardening"
HEAD = H.alembic_head()                    # the real head: later, non-SAP migrations may follow the last SAP revision (0065)
NEW_TABLES = ("ams_sap_gateway_attempts", "ams_sap_reconciliation_runs", "ams_sap_reconciliation_findings", "ams_sap_worker_heartbeat", "ams_sap_admission_reopenings")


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


async def t_disposable_loopback_database():
    u = urlparse(settings.DATABASE_URL)
    assert u.path.lstrip("/") == H.TEST_DB and H.TEST_DB.startswith("ams_sap_test_") and u.path.lstrip("/") != "ams_db"
    assert all(a[4][0] in ("127.0.0.1", "::1") for a in socket.getaddrinfo(u.hostname, u.port)), "not a loopback database"
    assert await rev() in (PREV, HEAD)
    if await rev() == PREV:
        r = alembic("upgrade", HEAD)
        assert r.returncode == 0, (r.stdout + r.stderr)[-600:]
    assert await rev() == HEAD and await n_tables() == 36


async def t_downgrade_then_upgrade_again():
    r = alembic("downgrade", PREV)
    assert r.returncode == 0, (r.stdout + r.stderr)[-600:]
    assert await rev() == PREV and await n_tables() == 27
    assert await H.scalar("select count(*) from information_schema.columns where table_name = 'ams_sap_payments' and column_name = 'review_reason'") == 0
    assert await H.scalar("select count(*) from information_schema.columns where table_name = 'ams_sap_semester_admissions' and column_name = 'reopen_count'") == 0
    assert "reopen_count" not in await H.scalar("select prosrc from pg_proc where proname = 'sap_admission_guard'"), "the 0059 guard is restored exactly"
    assert await H.scalar("select count(*) from ams_sap_environment") == 1, "0059 objects untouched"
    r = alembic("upgrade", HEAD)
    assert r.returncode == 0, (r.stdout + r.stderr)[-600:]
    assert await rev() == HEAD and await n_tables() == 36
    assert "reopen_count" in await H.scalar("select prosrc from pg_proc where proname = 'sap_admission_guard'")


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
    assert diffs == [], diffs[:6]


async def t_new_tables_guards_and_indexes():
    await H.engine.dispose()                      # the downgrade/upgrade round trip re-created enum types: drop pooled connections' cached type OIDs
    for t in ("ams_sap_gateway_attempts", "ams_sap_admission_reopenings"):
        for trg in (f"trg_{t}_append_only", f"trg_{t}_no_truncate"):
            assert await H.scalar("select count(*) from pg_trigger where tgname = :t", t=trg) == 1, trg
    assert await H.scalar("select count(*) from pg_indexes where indexname in ('uq_sap_recon_one_running', 'uq_sap_finding_open')") == 2
    # one running reconciliation pass at a time
    await H.sql("insert into ams_sap_reconciliation_runs (status, source, lookback_days) values ('running', 'worker', 7)")
    await db_error("insert into ams_sap_reconciliation_runs (status, source, lookback_days) values ('running', 'admin', 7)", "uq_sap_recon_one_running")
    await H.sql("insert into ams_sap_reconciliation_runs (status, source, lookback_days) values ('completed', 'admin', 7)")      # others are fine
    await H.sql("delete from ams_sap_reconciliation_runs")
    await db_error("insert into ams_sap_reconciliation_runs (status, source, lookback_days) values ('bogus', 'admin', 7)", "ck_sap_recon_status")
    # the structured review reason is constrained
    sc = await H.scenario("mg1")
    await H.to_payable(sc)
    pid = (await H.start_offline(sc)).json()["id"]
    await db_error("update ams_sap_payments set review_reason = 'because' where id = :p", "ck_sap_payment_review_reason", p=pid)
    await H.sql("update ams_sap_payments set review_reason = 'duplicate_payment' where id = :p", p=pid)
    # one OPEN finding per (payment, kind); a resolved one does not block a new one
    await H.sql("insert into ams_sap_reconciliation_findings (payment_id, kind) values (:p, 'manual_review')", p=pid)
    await db_error("insert into ams_sap_reconciliation_findings (payment_id, kind) values (:p, 'manual_review')", "uq_sap_finding_open", p=pid)
    await H.sql("update ams_sap_reconciliation_findings set resolved_at = now() where payment_id = :p", p=pid)
    await H.sql("insert into ams_sap_reconciliation_findings (payment_id, kind) values (:p, 'manual_review')", p=pid)
    await db_error("insert into ams_sap_reconciliation_findings (payment_id, kind) values (:p, 'nonsense')", "ck_sap_finding_kind", p=pid)
    # the attempt log is append-only and carries no payload column
    await H.sql("insert into ams_sap_gateway_attempts (payment_id, gateway_code, kind, outcome) values (:p, 'simulator', 'status_query', 'timeout')", p=pid)
    await db_error("update ams_sap_gateway_attempts set outcome = 'ok'", "append-only")
    await db_error("delete from ams_sap_gateway_attempts", "append-only")
    await db_error("truncate ams_sap_gateway_attempts", "append-only")
    await db_error("insert into ams_sap_gateway_attempts (payment_id, gateway_code, kind, outcome) values (:p, 'simulator', 'status_query', 'weird')", "ck_sap_attempt_outcome", p=pid)
    cols = {r[0] for r in (await H.sql("select column_name from information_schema.columns where table_name = 'ams_sap_gateway_attempts'")).all()}
    assert not ({"payload", "body", "response", "message", "secret"} & cols), cols


async def t_admission_guard_allows_only_a_recorded_reopening():
    sc = await H.scenario("mg2")
    await H.to_payable(sc)
    adm = sc["admission"]
    r = await H.call("POST", f"/sap/admin/admissions/{adm}/reject", sc["admin"], json={"remark": "rejected for the guard test"})
    assert r.status_code == 200, r.text
    assert await H.scalar("select status from ams_sap_semester_admissions where id = :a", a=adm) == "rejected"
    # direct writes, bypassing the application: rejected stays terminal without the recorded reopening
    await db_error("update ams_sap_semester_admissions set status = 'applied' where id = :a", "rejected is a terminal admission status", a=adm)
    await db_error("update ams_sap_semester_admissions set status = 'applied', reopen_count = 1 where id = :a", "rejected is a terminal admission status", a=adm)
    # a reopening record alone is not enough (the count must rise with it), and a record for another status does not match
    await H.sql("""insert into ams_sap_admission_reopenings (admission_id, seq, reopened_by, remark, previous_status, new_status)
                   values (:a, 1, :u, 'direct', 'rejected', 'clearance_approved')""", a=adm, u=sc["uid"])
    await db_error("update ams_sap_semester_admissions set status = 'clearance_approved' where id = :a", "rejected is a terminal admission status", a=adm)
    await db_error("update ams_sap_semester_admissions set status = 'applied', reopen_count = 1 where id = :a", "rejected is a terminal admission status", a=adm)
    await db_error("update ams_sap_semester_admissions set status = 'completed', reopen_count = 1 where id = :a", "terminal", a=adm)
    await db_error("update ams_sap_semester_admissions set reopen_count = 5 where id = :a", "reopen", a=adm)
    # the matching record + count + status is accepted - exactly once
    await H.sql("update ams_sap_semester_admissions set status = 'clearance_approved', reopen_count = 1 where id = :a", a=adm)
    await db_error("update ams_sap_semester_admissions set reopen_count = 9 where id = :a", "reopen count changes only", a=adm)
    # the reopening record is immutable
    await db_error("update ams_sap_admission_reopenings set remark = 'edited'", "append-only")
    await db_error("delete from ams_sap_admission_reopenings", "append-only")
    await db_error("insert into ams_sap_admission_reopenings (admission_id, seq, reopened_by, remark, previous_status, new_status) values (:a, 2, :u, '   ', 'rejected', 'applied')", "ck_sap_reopening_remark", a=adm, u=sc["uid"])
    await db_error("insert into ams_sap_admission_reopenings (admission_id, seq, reopened_by, remark, previous_status, new_status) values (:a, 1, :u, 'dup seq', 'rejected', 'applied')", "uq_sap_reopening_seq", a=adm, u=sc["uid"])
    # completed and cancelled remain terminal, and a fresh admission cannot start with a reopen count
    await H.sql("update ams_sap_semester_admissions set status = 'cancelled' where id = :a", a=adm)
    await db_error("update ams_sap_semester_admissions set status = 'applied' where id = :a", "cancelled is a terminal admission status", a=adm)
    # the unique indexes on admissions are unchanged (a reopened admission is the same row)
    assert await H.scalar("select count(*) from pg_indexes where indexname in ('uq_sap_admission_active_target') and indexdef like '%<> ''cancelled''%'") == 1
    assert await H.scalar("select count(*) from pg_constraint where conname = 'uq_sap_admission_student_window'") == 1


async def t_downgrade_is_refused_over_recorded_reopenings():
    assert await H.scalar("select count(*) from ams_sap_admission_reopenings") >= 1
    r = alembic("downgrade", PREV)
    assert r.returncode != 0 and "Refusing to downgrade" in (r.stdout + r.stderr), (r.stdout + r.stderr)[-500:]      # (it names the first populated protected table; each type is checked on its own below)
    assert await rev() == HEAD and await n_tables() == 36, "the failed downgrade changed nothing"


async def _purge(sql: str, **params):
    """Disposable database only: remove a protected test record through the harness's transaction-local maintenance setting."""
    async with H.AsyncSessionLocal() as db:
        await db.execute(H.text("select set_config('sap.allow_purge', 'on', true)"))
        await db.execute(H.text(sql), params)
        await db.commit()


async def _clear_protected():
    for t in ("ams_sap_gateway_attempts", "ams_sap_reconciliation_findings", "ams_sap_reconciliation_runs", "ams_sap_worker_heartbeat", "ams_sap_admission_reopenings"):
        await _purge(f"delete from {t}")
    await H.sql("update ams_sap_payments set review_reason = null where review_reason is not null")


async def t_downgrade_is_refused_for_every_protected_record_type_and_deletes_nothing():
    await _clear_protected()
    pid = await H.scalar("select id::text from ams_sap_payments limit 1")
    adm = await H.scalar("select id::text from ams_sap_semester_admissions limit 1")
    usr = await H.scalar("select id::text from ams_users limit 1")
    cases = [
        ("gateway attempt", "ams_sap_gateway_attempts", "insert into ams_sap_gateway_attempts (payment_id, gateway_code, kind, outcome) values (:p, 'simulator', 'status_query', 'timeout')", "select count(*) from ams_sap_gateway_attempts"),
        ("reconciliation finding", "ams_sap_reconciliation_findings", "insert into ams_sap_reconciliation_findings (payment_id, kind) values (:p, 'manual_review')", "select count(*) from ams_sap_reconciliation_findings"),
        ("reconciliation run", "ams_sap_reconciliation_runs", "insert into ams_sap_reconciliation_runs (status, source, lookback_days) values ('completed', 'admin', 7)", "select count(*) from ams_sap_reconciliation_runs"),
        ("worker heartbeat", "ams_sap_worker_heartbeat", "insert into ams_sap_worker_heartbeat (worker) values ('sap_expiry_worker')", "select count(*) from ams_sap_worker_heartbeat"),
        ("payment review reason", "ams_sap_payments.review_reason", "update ams_sap_payments set review_reason = 'duplicate_payment' where id = :p", "select count(*) from ams_sap_payments where review_reason is not null"),
        ("admission reopening", "ams_sap_admission_reopenings", "insert into ams_sap_admission_reopenings (admission_id, seq, reopened_by, remark, previous_status, new_status) values (:a, 99, :u, 'kept', 'rejected', 'applied')", "select count(*) from ams_sap_admission_reopenings"),
    ]
    for label, name, insert, count in cases:
        await _clear_protected()
        await H.sql(insert, p=pid, a=adm, u=usr)
        before = await H.scalar(count)
        assert before == 1, (label, before)
        r = alembic("downgrade", PREV)
        text = r.stdout + r.stderr
        assert r.returncode != 0 and "Refusing to downgrade" in text and name in text, (label, text[-400:])
        assert "SAP_ALLOW_DESTRUCTIVE_DOWNGRADE" in text, "the refusal names the documented override"
        assert await rev() == HEAD and await n_tables() == 36, f"{label}: the refused downgrade changed nothing"
        assert await H.scalar(count) == before, f"{label}: nothing was deleted"
    await _clear_protected()


async def t_the_documented_override_is_the_only_way_to_discard_protected_records():
    await _clear_protected()
    pid = await H.scalar("select id::text from ams_sap_payments limit 1")
    await H.sql("insert into ams_sap_gateway_attempts (payment_id, gateway_code, kind, outcome) values (:p, 'simulator', 'status_query', 'timeout')", p=pid)
    assert alembic("downgrade", PREV).returncode != 0 and await rev() == HEAD, "refused without the override"
    r = alembic("downgrade", PREV, SAP_ALLOW_DESTRUCTIVE_DOWNGRADE="1")
    assert r.returncode == 0, (r.stdout + r.stderr)[-500:]
    assert await rev() == PREV and await n_tables() == 27, "with explicit authorization the tables are dropped together with their contents (policy of 0053-0057)"
    r = alembic("upgrade", HEAD)
    assert r.returncode == 0 and await rev() == HEAD and await n_tables() == 36
    assert await H.scalar("select count(*) from ams_sap_gateway_attempts") == 0, "(and nothing is invented back)"
    # with every protected table empty the plain downgrade works and the chain is restored
    assert alembic("downgrade", PREV).returncode == 0 and await rev() == PREV
    assert alembic("upgrade", HEAD).returncode == 0 and await rev() == HEAD


TESTS = [
    ("precondition: disposable loopback database; 0060 applied", t_disposable_loopback_database),
    ("0060 downgrade restores the 0059 guard; upgrade again", t_downgrade_then_upgrade_again),
    ("migrated schema matches the models exactly", t_schema_matches_models),
    ("new tables: append-only logs, one running pass, one open finding, review-reason constraint", t_new_tables_guards_and_indexes),
    ("rejected is terminal unless a matching reopening is recorded (direct writes)", t_admission_guard_allows_only_a_recorded_reopening),
    ("downgrade is REFUSED over recorded admission reopenings", t_downgrade_is_refused_over_recorded_reopenings),
    ("downgrade is REFUSED for every protected record type and deletes nothing", t_downgrade_is_refused_for_every_protected_record_type_and_deletes_nothing),
    ("the documented override is the only way to discard protected records", t_the_documented_override_is_the_only_way_to_discard_protected_records),
]

if __name__ == "__main__":
    entry("SAP Phase 3 migration 0060", TESTS, world=True)
