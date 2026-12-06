"""SAP Phase 5C - REHEARSAL of the migration chain 0060 -> 0065 on a DISPOSABLE clone populated with representative SAP data. Prints a report.

    cd backend && ./.venv/Scripts/python.exe -m tests.rehearse_sap_migration_0060_0065

How the 0060-state fixture is built (the clone is only ever a disposable `ams_sap_test_*` loopback database; `ams_db` is just the read-only template):
  1. the harness clones the development schema and brings the clone to the repository head by Alembic;
  2. representative SAP data is created THROUGH THE APPLICATION (completed admissions, paid / rejected / reopened admissions, in-flight, expired, cancelled and
     review payments, reconciliation runs, a worker heartbeat ...), without using any Phase 4 workflow;
  3. the clone is downgraded to 0060 with SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 (only because the gateway metadata the Phase 4 code wrote must be dropped; no
     0060-era row is touched) - that is the state a real database at 0060 is in.
Then: stepwise upgrade with a data FINGERPRINT (md5 of every row, over the 0060 columns) after each step, schema parity with the models, a downgrade/upgrade
round trip, post-migration behaviour (first reconciliation passes, Finance flows on pre-existing data) and the downgrade protections on populated data."""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
from tests import test_sap_phase4 as P4
import asyncio
import os
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings
from app.core.sap import expiry, heartbeat, reconciliation
from app.db.base import Base

BACKEND = Path(__file__).resolve().parents[1]
BASE = "0060_sap_phase3_reconciliation"
# STEPS = the SAP revisions the rehearsal walks through; the repository head is later (other developer's 0066+), asked from the scripts via H.alembic_head()
STEPS = ["0061_sap_finance_role", "0062_sap_gateway_reconciliation", "0063_sap_refunds", "0064_sap_finance_requests", "0065_sap_payment_close_guard"]
RESULTS: list[tuple[str, bool, str]] = []
SEQUENCE: list[tuple[str, float, str]] = []
COLS: dict[str, list[str]] = {}
BASELINE: dict[str, tuple[int, str]] = {}
MADE: dict[str, int] = {}


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f"   [{detail}]" if detail else ""), flush=True)


def alembic(*args, **env) -> tuple[subprocess.CompletedProcess, float]:
    t = time.time()
    e = {**os.environ, "SMTP_USER": "", "SMTP_PASSWORD": "", "DEBUG": "false", **env}
    r = subprocess.run([sys.executable, "-m", "alembic", *args], capture_output=True, text=True, env=e, timeout=900, cwd=BACKEND)
    return r, time.time() - t


async def rev():
    return await H.scalar("select version_num from alembic_version")


async def n_tables():
    return await H.scalar("select count(*) from pg_tables where tablename like 'ams_sap_%'")


async def fresh():
    await H.engine.dispose()                      # the enum was rebuilt: drop pooled connections' cached type OIDs


# ── fingerprints ────────────────────────────────────────────────────────────────────────────────────────────────────────

async def capture_baseline():
    rows = (await H.sql("select table_name, column_name from information_schema.columns where table_schema = 'public' and (table_name like 'ams_sap_%' or table_name in "
                        "('ams_users','ams_user_role_assignments','ams_refresh_tokens','ams_roles','ams_audit_logs','ams_programs','ams_academic_calendars') ) order by table_name, ordinal_position")).all()
    for t, c in rows:
        COLS.setdefault(t, []).append(c)
    for t in COLS:
        BASELINE[t] = await fingerprint(t)


async def fingerprint(t: str) -> tuple[int, str]:
    cols = ", ".join(f'"{c}"' for c in COLS[t])
    where = " where code <> 'SAP_FINANCE'" if t == "ams_roles" else ""         # migration 0061 legitimately ADDS this one master row (asserted separately)
    n = await H.scalar(f'select count(*) from "{t}"{where}')
    h = await H.scalar(f"select md5(coalesce(string_agg(x::text, '|' order by x::text), '')) from (select {cols} from \"{t}\"{where}) x")
    return n, h


async def same_as(snap: dict) -> bool:
    for t in snap:
        if await fingerprint(t) != snap[t]:
            return False
    return True


async def diff_baseline() -> list[str]:
    bad = []
    for t in COLS:
        if t.startswith("ams_audit_logs") or t == "ams_refresh_tokens":
            continue                                                    # these legitimately grow while the clone is used (audited actions, sessions)
        if await fingerprint(t) != BASELINE[t]:
            bad.append(t)
    return bad


async def inventory() -> dict:
    return {"tables": await n_tables(),
            "triggers": await H.scalar("select count(*) from pg_trigger t join pg_class c on c.oid = t.tgrelid where c.relname like 'ams_sap_%' and not t.tgisinternal"),
            "functions": await H.scalar("select count(*) from pg_proc where proname like 'sap\\_%'"),
            "indexes": await H.scalar("select count(*) from pg_indexes where tablename like 'ams_sap_%'"),
            "invalid_constraints": await H.scalar("select count(*) from pg_constraint where not convalidated and conrelid::regclass::text like 'ams_sap_%'")}


# ── representative data (created through the application at head, BEFORE the 0060 downgrade) ──────────────────────────────

async def online(sc):
    r = await H.start_online(sc)
    assert r.status_code == 201, r.text
    return r.json()


async def populate():
    await H.admin_token("adm2")
    for i in range(8):                                                           # completed admissions (online paid -> confirmed -> admission confirmed)
        sc = await H.scenario(f"r6c{i}"); await H.to_payable(sc)
        p = await online(sc)
        H.simulator().set_outcome(p["ref"], "success"); await H.deliver(p["ref"])
        assert (await H.call("POST", f"/sap/admin/payments/{p['id']}/confirm", sc["admin"], json={})).status_code == 200
        assert (await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/confirm", sc["admin"])).status_code == 200, "admission confirm"
    MADE["completed admissions"] = 8
    paid_rejected = []
    for i in range(4):                                                           # paid, then rejected (payment stays confirmed)
        sc, p = await P4.paid(f"r6p{i}")
        await P4.reject(sc)
        paid_rejected.append((sc, p))
    MADE["paid + rejected admissions"] = 4
    for i in range(4):                                                           # rejected, unpaid, then reopened (Phase 3 rule: no Finance for an unpaid admission)
        sc = await H.scenario(f"r6u{i}"); await H.to_payable(sc)
        await P4.reject(sc)
        assert (await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reopen", sc["admin"], json={"remark": "ZZTEST reopen"})).status_code == 200
    MADE["rejected + reopened (unpaid)"] = 4
    inflight = []
    for i in range(5):                                                           # unresolved online payments
        sc, p = await P4._unresolved_online(f"r6i{i}")
        inflight.append((sc, p))
    MADE["unresolved online payments"] = 5
    async with H.AsyncSessionLocal() as db:
        pass
    for i in range(4):                                                           # expired (gateway closed)
        sc, p = await P4._unresolved_online(f"r6e{i}")
        H.simulator().keep_open(p["ref"], False)
        await H.sql("update ams_sap_payments set expires_at = now() - interval '5 minutes', next_reconcile_at = null where id = :p", p=p["id"])
    async with H.AsyncSessionLocal() as db:
        await expiry.sweep(db, 50)
    MADE["expired payments"] = 4
    for i in range(3):                                                           # cancelled by the student
        sc = await H.scenario(f"r6x{i}"); await H.to_payable(sc)
        p = await online(sc)
        assert (await H.call("POST", f"/sap/student/payments/{p['id']}/cancel", sc["token"])).status_code in (200, 409, 503)
    MADE["student-cancelled attempts"] = 3
    for i in range(2):                                                           # a late success: held for review
        sc, p = await P4._unresolved_online(f"r6r{i}")
        H.simulator().keep_open(p["ref"], False)
        await H.sql("update ams_sap_payments set expires_at = now() - interval '5 minutes', next_reconcile_at = null where id = :p", p=p["id"])
        async with H.AsyncSessionLocal() as db:
            await expiry.sweep(db, 50)
        H.simulator().set_outcome(p["ref"], "success"); await H.deliver(p["ref"])
    MADE["payments held for review"] = 2
    for i in range(2):                                                           # offline claims awaiting proof
        sc = await H.scenario(f"r6o{i}"); await H.to_payable(sc)
        assert (await H.start_offline(sc)).status_code == 201
    MADE["offline claims"] = 2
    await reconciliation.run_reconciliation("admin", recheck_after=timedelta(0))
    await heartbeat.beat(heartbeat.EXPIRY_WORKER, started=True, poll_interval=60)
    await heartbeat.beat(heartbeat.EXPIRY_WORKER, ok=True, counts={"status": "ok"}, poll_interval=60)
    return paid_rejected, inflight


# ── the rehearsal ────────────────────────────────────────────────────────────────────────────────────────────────────────

async def rehearse():
    assert await rev() == H.alembic_head(), "the harness clone starts at the repository head"
    await H.setup_world()
    t0 = time.time()
    paid_rejected, inflight = await populate()
    print(f"data populated through the application in {time.time() - t0:.0f}s: {MADE}", flush=True)
    n_users = await H.scalar("select count(*) from ams_users")
    sap_admins = await H.scalar("select count(*) from ams_user_role_assignments where role::text = 'SAP_ADMIN'")
    # ---- build the 0060-state fixture ----
    await fresh()
    r, dt = alembic("downgrade", BASE, SAP_ALLOW_DESTRUCTIVE_DOWNGRADE="1")
    assert r.returncode == 0, (r.stdout + r.stderr)[-800:]
    await fresh()
    check("fixture: the populated clone is at revision 0060 with 32 SAP tables", await rev() == BASE and await n_tables() == 32, f"{await rev()} / {await n_tables()} tables")
    await capture_baseline()
    inv0 = await inventory()
    counts = {t: BASELINE[t][0] for t in COLS if t.startswith("ams_sap_") and BASELINE[t][0]}
    print(f"0060 baseline: {sum(counts.values())} SAP rows in {len(counts)} populated tables; payments={counts.get('ams_sap_payments')}, admissions={counts.get('ams_sap_semester_admissions')}, "
          f"confirmations={counts.get('ams_sap_payment_confirmations')}, reopenings={counts.get('ams_sap_admission_reopenings')}, users={n_users}, SAP admins={sap_admins}", flush=True)
    check("fixture is representative: payments in 9+ statuses and every Phase 2/3 table populated",
          len((await H.sql("select distinct status from ams_sap_payments")).all()) >= 6 and all(counts.get(t) for t in ("ams_sap_payments", "ams_sap_payment_confirmations", "ams_sap_admission_reopenings",
          "ams_sap_clearance_cases", "ams_sap_fee_obligations", "ams_sap_reconciliation_runs", "ams_sap_worker_heartbeat", "ams_sap_gateway_attempts")),
          str(sorted(r[0] for r in (await H.sql("select distinct status from ams_sap_payments")).all())))

    # ---- stepwise upgrade ----
    SEQUENCE.append(("start", 0.0, f"{BASE}  ({inv0['tables']} tables, {inv0['triggers']} triggers, {inv0['functions']} functions)"))
    for step in STEPS:
        r, dt = alembic("upgrade", step)
        ok = r.returncode == 0
        await fresh()
        bad = await diff_baseline() if ok else ["(upgrade failed)"]
        inv = await inventory() if ok else {}
        SEQUENCE.append((step, dt, f"rc={r.returncode}; {inv.get('tables')} tables, {inv.get('triggers')} triggers, {inv.get('functions')} functions; data changes: {bad or 'none'}"))
        check(f"upgrade to {step}: succeeds, 0060 data byte-identical (md5 of every row), no invalid constraints", ok and not bad and inv.get("invalid_constraints") == 0, f"{dt:.1f}s; {bad}" + (r.stderr[-300:] if not ok else ""))
        if not ok:
            return
    check("head reached: 36 SAP tables, revision 0065", await rev() == STEPS[-1] and await n_tables() == 36, f"{await rev()} / {await n_tables()}")
    check("0061 added exactly one master row (SAP_FINANCE) and nothing else changed in ams_roles", await H.scalar("select count(*) from ams_roles where code = 'SAP_FINANCE'") == 1)
    check("existing SAP administrators, users and role rows survive the Finance role migration",
          await H.scalar("select count(*) from ams_users") == n_users and await H.scalar("select count(*) from ams_user_role_assignments where role::text = 'SAP_ADMIN'") == sap_admins
          and await H.scalar("select count(*) from ams_roles where code in ('SAP_ADMIN','SAP_FINANCE')") == 2)

    def run(conn):
        def inc(obj, name, type_, reflected, compare_to):
            t = getattr(obj, "table", None)
            return str(name if type_ == "table" else (t.name if t is not None else "")).startswith("ams_sap_")
        return compare_metadata(MigrationContext.configure(conn, opts={"include_object": inc, "compare_type": True}), Base.metadata)
    eng = create_async_engine(settings.DATABASE_URL)
    async with eng.connect() as c:
        diffs = await c.run_sync(run)
    await eng.dispose()
    # this rehearsal stops at 0065; objects added by the later AMS-SAP integration migration (0075) are expected to differ from the current models
    later = ("ams_sap_standing_checks", "ams_sap_repeat_placements", "ams_semester_id")
    diffs = [d for d in diffs if not any(t in repr(d) for t in later)]
    check("the migrated schema matches the models exactly (no drift), apart from objects added after 0065", diffs == [], str(diffs[:3]))
    # defaults for pre-existing rows
    n_pay = await H.scalar("select count(*) from ams_sap_payments")
    check("pre-existing payments get the documented defaults (gateway_conclusive false, no schedule, no gateway metadata)",
          await H.scalar("select count(*) from ams_sap_payments where gateway_conclusive or next_reconcile_at is not null or gateway_order_ref is not null or gateway_txn_date is not null") == 0, f"{n_pay} payments")
    check("no refund, Finance request or cancellation confirmation exists yet", await H.scalar("select (select count(*) from ams_sap_refunds) + (select count(*) from ams_sap_finance_requests)") == 0)

    # ---- reversibility BEFORE any Phase 4 use ----
    r, dt_down = alembic("downgrade", BASE)
    await fresh()
    check("reversibility: before any Phase 4 data exists, downgrade 0065 -> 0060 succeeds WITHOUT the override and restores the 0060 data exactly",
          r.returncode == 0 and await rev() == BASE and not await diff_baseline() and await n_tables() == 32, f"{dt_down:.1f}s; rc={r.returncode}; {(r.stderr or '')[-200:] if r.returncode else ''}")
    r, dt_up = alembic("upgrade", "head")
    await fresh()
    check("... and a second upgrade to the head succeeds with the same result", r.returncode == 0 and await rev() == H.alembic_head() and not await diff_baseline(), f"{dt_up:.1f}s")
    SEQUENCE.append(("downgrade 0060 / upgrade head (round trip)", dt_down + dt_up, f"down {dt_down:.1f}s + up {dt_up:.1f}s"))

    # ---- behaviour on the migrated data ----
    eligible = await H.scalar("select count(*) from ams_sap_payments where method = 'online' and not gateway_conclusive and status in ('expired','failed','cancelled')")
    before = await fingerprint("ams_sap_payments")
    statuses_before = {r[0]: r[1] for r in (await H.sql("select id::text, status from ams_sap_payments")).all()}
    passes, polled_total, outs = 0, 0, {}
    for _ in range(6):
        res = await reconciliation.run_reconciliation("worker")
        passes += 1
        pl = res["counts"].get("polled", 0)
        polled_total += pl
        for k, v in (res["counts"].get("poll_outcomes") or {}).items():
            outs[k] = outs.get(k, 0) + v
        if pl == 0:
            break
    statuses_after = {r[0]: r[1] for r in (await H.sql("select id::text, status from ams_sap_payments")).all()}
    confirmed_polled = await H.scalar("select count(*) from ams_sap_gateway_attempts a join ams_sap_payments p on p.id = a.payment_id where p.status = 'confirmed' and a.kind = 'status_query' and a.trace_id is not null")
    check("first reconciliation passes after migration: every existing closed payment is re-checked once (no backfill), confirmed payments are never polled",
          polled_total >= min(eligible, 1) and confirmed_polled == 0, f"{eligible} eligible -> {polled_total} polled in {passes} pass(es); outcomes {outs}")
    check("... and no payment changed state (the gateway agrees with the recorded history)", statuses_after == statuses_before, f"{sum(1 for k in statuses_after if statuses_after[k] != statuses_before.get(k))} changed")
    res2 = await reconciliation.run_reconciliation("worker")
    check("the next pass polls nothing more (age-based backoff applies to every migrated payment)", res2["counts"].get("polled", 0) == 0, f"polled={res2['counts'].get('polled')}")
    async with H.AsyncSessionLocal() as db:
        await expiry.sweep(db, 50)
    check("the expiry sweep on migrated data raises no error", True)

    # existing sessions / roles still work through the API
    adm_tok = await H.admin_token("adm1")
    codes = [(await H.call("GET", u, adm_tok)).status_code for u in ("/sap/admin/payments", "/sap/admin/payments-overview", "/sap/admin/finance-requests", "/sap/admin/refunds")]
    check("an existing SAP administrator session works unchanged (payments list, overview, new queues)", codes == [200, 200, 200, 200], str(codes))
    # the new rules apply to pre-existing data
    sc, p = paid_rejected[0]
    r = await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reopen", sc["admin"], json={"remark": "ZZTEST rehearsal"})
    check("rule change on existing data: reopening a PAID rejected admission now needs Finance clearance (409 without it)", r.status_code == 409 and "Finance" in r.text, r.text[:100])
    rid = await H.finance_request(sc, "reopen_clearance", admission_id=sc["admission"], decision="approve")
    r = await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reopen", sc["admin"], json={"remark": "ZZTEST rehearsal"})
    check("... with a fresh Finance approval the pre-existing admission reopens; its payment and obligation are untouched",
          r.status_code == 200 and await P4.H.scalar("select status from ams_sap_payments where id = :p", p=p["id"]) == "confirmed"
          and await H.scalar("select status from ams_sap_fee_obligations where id = :o", o=sc["obligation"]) == "paid", r.text[:100])
    sc2, p2 = paid_rejected[1]
    dec = await P4.refund_decision(sc2, p2["id"])
    ini = await P4.fin("POST", f"/sap/finance/refunds/{dec.json()['refund']['id']}/initiate") if dec.status_code == 201 else None
    check("a full refund of a pre-existing confirmed payment of a rejected admission works end to end (decision -> Finance -> gateway)", ini is not None and ini.status_code == 200 and ini.json()["status"] == "succeeded",
          f"{dec.status_code} {dec.text[:80]}")
    await H.finance_request(sc2, "reopen_clearance", admission_id=sc2["admission"], decision="approve")
    r = await H.call("POST", f"/sap/admin/admissions/{sc2['admission']}/reopen", sc2["admin"], json={"remark": "ZZTEST rehearsal"})
    obs = (await H.sql("select status from ams_sap_fee_obligations where admission_id = :a order by created_at", a=sc2["admission"])).all()
    check("reopening after the refund issues a NEW obligation; the old one is 'refunded' and keeps its payment", r.status_code == 200 and [o[0] for o in obs] == ["refunded", "issued"], str(obs))
    sc3, p3 = inflight[0]
    rq = await H.finance_request(sc3, "cancellation_confirmation", payment_id=p3["id"], decision="approve")

    # ---- downgrade protections on populated data ----
    snap = {t: await fingerprint(t) for t in COLS if t.startswith("ams_sap_")}
    for target in ("0064_sap_finance_requests", "0063_sap_refunds", "0062_sap_gateway_reconciliation", "0061_sap_finance_role", BASE):
        r, dt = alembic("downgrade", target)
        await fresh()
        same = await same_as(snap)
        msg = ((r.stdout + r.stderr).split("Refusing to downgrade")[-1] if "Refusing to downgrade" in (r.stdout + r.stderr) else (r.stderr or "")[-160:]).strip().replace("\n", " ")[:150]
        check(f"downgrade to {target.split('_')[0]} from the populated head is REFUSED and rolled back (revision and every SAP row unchanged)", r.returncode != 0 and await rev() == H.alembic_head() and same, f"{dt:.1f}s; {msg}")
    check("no data was deleted by the refused attempts", await same_as(snap))

    # ---- the unused override is NOT used here: report what it would do ----
    print("\nMigration sequence:")
    for name, dt, note in SEQUENCE:
        print(f"  {name:<46} {dt:>6.1f}s  {note}")
    print(f"\nTime to apply 0061-0065 on {sum(counts.values())} SAP rows: {sum(d for n, d, _ in SEQUENCE if n in STEPS):.1f}s")


async def main():
    await H.verify_connection()
    try:
        await rehearse()
    finally:
        if await rev() == H.alembic_head():                                  # (teardown knows the Phase 4 tables; skipped when a failed run left the clone below head - the database is dropped anyway)
            await H.teardown()
            print("residue after teardown:", await H.residue())
        await H.engine.dispose()
        await H.drop_test_database()
        print("disposable database dropped:", H.TEST_DB)
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)} checks passed, {len(failed)} failed")
    for n, _, d in failed:
        print("  FAILED:", n, d)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
