"""SAP Phase 5C - VOLUME measurements of reconciliation and the Admin / Finance queues on a DISPOSABLE database. Prints a report; not a pass/fail test.

    cd backend && ./.venv/Scripts/python.exe -m tests.volume_sap_queues            # default dataset
    VOLUME_PAYMENTS=60000 ./.venv/Scripts/python.exe -m tests.volume_sap_queues    # bigger

Dataset: real application-created rows are used as TEMPLATES and replicated in bulk with SQL (`INSERT ... SELECT ... generate_series`); user triggers are disabled on the
target tables ONLY for that bulk load (disposable database), so the rows are shaped like real ones without running 30 000 workflows. Rows spread over the last 7 days
(the default reconciliation lookback). Measured: wall time (p50 / p95 over repeated calls), the NUMBER OF SQL STATEMENTS per request (N+1 detector), and the slowest
SQL statements with their plan's scan types, for every queue / list an administrator or Finance user opens and for the background reconciliation / sweep queries."""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
from tests import test_sap_phase4 as P4
import asyncio
import os
import statistics
import time
from datetime import timedelta

from sqlalchemy import event

from app.core.config import settings
from app.core.sap import expiry, reconciliation

N_PAY = int(os.environ.get("VOLUME_PAYMENTS", "30000"))
N_ATT = N_PAY * 2
N_REF = max(N_PAY // 4, 2000)
N_REQ = max(N_PAY // 4, 2000)
N_FIND = min(N_PAY // 10, 3000)
STMTS: list[list] = []                    # (statement, ms) collected for the measured operation
_t = [0.0]


def _install_counter() -> None:
    eng = H.engine.sync_engine

    @event.listens_for(eng, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, context, executemany):
        conn.info.setdefault("t", []).append(time.perf_counter())

    @event.listens_for(eng, "after_cursor_execute")
    def _after(conn, cursor, statement, parameters, context, executemany):
        STMTS.append([statement, (time.perf_counter() - conn.info["t"].pop()) * 1000])


async def bulk(table: str, n: int, overrides: dict, template_where: str, extra_from: str = "", extra_where: str = "") -> int:
    """INSERT n rows shaped like the template row, with per-row overrides (SQL expressions over `g` and `x`)."""
    cols = [r[0] for r in (await H.sql("select column_name from information_schema.columns where table_schema = 'public' and table_name = :t and is_generated = 'NEVER' "
                                       "and is_identity = 'NO' order by ordinal_position", t=table)).all()]
    sel = ", ".join(overrides.get(c, f"x.{c}") for c in cols)
    sql = (f"insert into {table} ({', '.join(cols)}) select {sel} from (select * from {table} where {template_where} limit 1) x cross join generate_series(1, {n}) g {extra_from} {extra_where}")
    async with H.AsyncSessionLocal() as db:
        await db.execute(H.text(f"alter table {table} disable trigger user"))
        await db.commit()
    try:
        async with H.AsyncSessionLocal() as db:
            await db.execute(H.text(sql))
            await db.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"BULK LOAD OF {table} FAILED: {str(exc)[:500]}", flush=True)
        print(f"SQL: {sql[:900]}", flush=True)
        raise
    finally:
        async with H.AsyncSessionLocal() as db:
            await db.execute(H.text(f"alter table {table} enable trigger user"))
            await db.commit()
    return await H.scalar(f"select count(*) from {table}")


async def build_dataset() -> dict:
    await H.setup_world()
    fin = await H.finance_token()
    paid = []
    for i in range(12):                                                         # real, valid rows used as templates (and as the FK anchors for the bulk rows)
        sc, p = await P4.paid(f"v{i}")
        await P4.reject(sc)
        paid.append((sc, p))
    for sc, p in paid[:8]:
        d = await P4.refund_decision(sc, p["id"])
        await H.call("POST", f"/sap/finance/refunds/{d.json()['refund']['id']}/initiate", fin)
    sc, p = paid[9]
    rid = await H.finance_request(sc, "reopen_clearance", admission_id=sc["admission"])                  # pending
    scx, px = await P4._unresolved_online("vx")
    await H.finance_request(scx, "expiry_confirmation", payment_id=px["id"], decision="reject", decision_remark="template")
    exp, pe = await P4._unresolved_online("ve")
    H.simulator().keep_open(pe["ref"], False)
    await H.sql("update ams_sap_payments set expires_at = now() - interval '5 minutes', next_reconcile_at = null where id = :p", p=pe["id"])
    async with H.AsyncSessionLocal() as db:
        await expiry.sweep(db, 50)                                              # an EXPIRED online payment = the payment template
    await reconciliation.run_reconciliation("admin", recheck_after=timedelta(0))   # attempts / run / (findings) templates
    n_ob = await H.scalar("select count(*) from ams_sap_fee_obligations")
    t0 = time.time()
    ob = "(select row_number() over (order by id) rn, id, student_id from ams_sap_fee_obligations) o"
    await bulk("ams_sap_payments", N_PAY, {
        "id": "gen_random_uuid()", "obligation_id": "o.id", "student_id": "o.student_id", "merchant_order_ref": "'VOL-' || md5(g::text || random()::text)",
        "idempotency_key": "md5(g::text || random()::text)", "status": "(array['expired','cancelled','failed'])[1 + g % 3]",
        "created_at": "now() - (g % 7) * interval '1 day' - (g % 1380) * interval '1 minute' - interval '40 minutes'",
        "updated_at": "now() - (g % 7) * interval '1 day' - (g % 1380) * interval '1 minute'",
        "expires_at": "now() - (g % 7) * interval '1 day' - (g % 1380) * interval '1 minute' - interval '10 minutes'",
        "gateway_conclusive": "false", "next_reconcile_at": "null"},
        template_where="method = 'online' and status = 'expired'", extra_from=f"join {ob} on o.rn = 1 + (g % {n_ob})")
    pay_ids = "(select id from ams_sap_payments where merchant_order_ref like 'VOL-%')"
    await bulk("ams_sap_gateway_attempts", N_ATT, {
        "id": "gen_random_uuid()", "payment_id": f"(select id from ams_sap_payments where merchant_order_ref like 'VOL-%' offset (g % {N_PAY}) limit 1)" if False else "p.id",
        "outcome": "(array['ok','ok','ok','ok','ok','ok','ok','timeout','connection','service_error'])[1 + g % 10]",
        "attempted_at": "now() - (g % 2880) * interval '1 minute'", "trace_id": "'VOL' || md5(g::text)"},
        template_where="kind = 'status_query'", extra_from=f"join (select id, row_number() over (order by id) rn from ams_sap_payments where merchant_order_ref like 'VOL-%') p on p.rn = 1 + (g % {N_PAY})")
    await bulk("ams_sap_reconciliation_findings", N_FIND, {
        "id": "gen_random_uuid()", "payment_id": "p.id", "kind": "'gateway_unresolved'", "first_seen_at": "now() - (g % 1440) * interval '1 minute'",
        "last_seen_at": "now() - (g % 60) * interval '1 minute'", "resolved_at": "null"},
        template_where="true", extra_from=f"join (select id, row_number() over (order by id) rn from ams_sap_payments where merchant_order_ref like 'VOL-%') p on p.rn = g")
    real_conf = "(select id, amount, row_number() over (order by id) rn from ams_sap_payments where status = 'confirmed')"
    n_conf = await H.scalar("select count(*) from ams_sap_payments where status = 'confirmed'")
    await bulk("ams_sap_refunds", N_REF, {
        "id": "gen_random_uuid()", "payment_id": "c.id", "amount": "c.amount", "status": "(array['failed','withdrawn','failed'])[1 + g % 3]",
        "merc_refund_ref_no": "'SAPR-' || md5(g::text || random()::text)", "created_at": "now() - (g % 7) * interval '1 day' - (g % 1380) * interval '1 minute'",
        "eligible_at": "now() - (g % 7) * interval '1 day' - (g % 1380) * interval '1 minute'", "updated_at": "now()"},
        template_where="status = 'succeeded'", extra_from=f"join {real_conf} c on c.rn = 1 + (g % {n_conf})")
    await bulk("ams_sap_refund_history", N_REF, {
        "id": "gen_random_uuid()", "refund_id": "r.id", "to_status": "r.status", "from_status": "null", "at": "r.created_at"},
        template_where="true", extra_from="join (select id, status, created_at, row_number() over (order by id) rn from ams_sap_refunds where merc_refund_ref_no like 'SAPR-%' and id not in "
        "(select refund_id from ams_sap_refund_history)) r on r.rn = g")
    await bulk("ams_sap_finance_requests", N_REQ, {
        "id": "gen_random_uuid()", "payment_id": "p.id", "status": "(array['rejected','withdrawn','rejected'])[1 + g % 3]",
        "requested_at": "now() - (g % 7) * interval '1 day' - (g % 1380) * interval '1 minute'", "decided_at": "now() - (g % 7) * interval '1 day' - (g % 1380) * interval '1 minute' + interval '3 minutes'"},
        template_where="kind = 'expiry_confirmation' and status = 'rejected'", extra_from=f"join (select id, row_number() over (order by id) rn from ams_sap_payments where merchant_order_ref like 'VOL-%') p on p.rn = g")
    await H.sql("analyze")
    return {"seconds_to_load": round(time.time() - t0, 1), "payments": await H.scalar("select count(*) from ams_sap_payments"), "attempts": await H.scalar("select count(*) from ams_sap_gateway_attempts"),
            "refunds": await H.scalar("select count(*) from ams_sap_refunds"), "finance_requests": await H.scalar("select count(*) from ams_sap_finance_requests"),
            "findings": await H.scalar("select count(*) from ams_sap_reconciliation_findings"), "admissions": await H.scalar("select count(*) from ams_sap_semester_admissions")}


REPORT: list[tuple[str, float, float, int, str]] = []


async def measure(label: str, fn, reps: int = 8):
    """Run `fn` reps times; wall time p50 / p95 and SQL statements per call; remember the slowest statements of the last run."""
    times, counts = [], []
    slow: list[tuple[float, str]] = []
    for i in range(reps):
        STMTS.clear()
        t = time.perf_counter()
        r = await fn()
        times.append((time.perf_counter() - t) * 1000)
        counts.append(len(STMTS))
        if i == reps - 1:
            slow = sorted(((ms, st) for st, ms in STMTS), reverse=True)[:2]
        code = getattr(r, "status_code", 200)
        assert code == 200, (label, code, getattr(r, "text", "")[:200])
    times.sort()
    p95 = times[min(len(times) - 1, int(len(times) * 0.95))]
    REPORT.append((label, statistics.median(times), p95, int(statistics.median(counts)), "; ".join(f"{ms:.0f}ms {st.strip()[:90]!r}" for ms, st in slow[:1])))


async def explain_slowest() -> None:
    print("\nExecution plans for the heaviest background queries (EXPLAIN ANALYZE):")
    for label, sql in (
        ("expiry sweep selection (due, past expiry)", "select id from ams_sap_payments where method = 'online' and status in ('created','initiated','pending') and expires_at <= now() order by expires_at limit 20"),
        ("reconciliation re-poll selection", "select id from ams_sap_payments p where method = 'online' and gateway_conclusive = false and (next_reconcile_at is null or next_reconcile_at <= now()) "
         "and status in ('expired','failed','cancelled') and created_at >= now() - interval '7 days' and not exists (select 1 from ams_sap_payment_status_history h where h.payment_id = p.id and h.to_status = 'needs_review') "
         "order by next_reconcile_at asc nulls first, created_at limit 50"),
        ("admin refund list (all, newest first)", "select id from ams_sap_refunds order by created_at desc limit 50"),
        ("admin Finance-request list (pending)", "select id from ams_sap_finance_requests where status = 'pending' order by requested_at desc limit 100"),
        ("24h gateway trouble counters", "select outcome, count(*) from ams_sap_gateway_attempts where attempted_at >= now() - interval '24 hours' and outcome not in ('ok','unknown_status') group by outcome"),
    ):
        rows = (await H.sql("explain (analyze, buffers) " + sql)).all()
        text = "\n".join(r[0] for r in rows)
        scans = sorted({w for w in ("Seq Scan", "Index Scan", "Index Only Scan", "Bitmap Heap Scan", "Sort", "Hash Anti Join", "Nested Loop") if w in text})
        total = [r[0] for r in rows if "Execution Time" in r[0]]
        print(f"  {label:<46} {total[0].strip() if total else '':<28} nodes: {', '.join(scans)}")


async def main():
    await H.verify_connection()
    try:
        ds = await build_dataset()
        print("dataset:", ds, flush=True)
        _install_counter()
        adm = await H.admin_token("adm1")
        fin = await H.finance_token()
        g = lambda path, tok: (lambda: H.call("GET", path, tok))
        # ── administrator queues and lists ──
        await measure("admin  GET /sap/admin/finance-requests?limit=200 (all)", g("/sap/admin/finance-requests?limit=200", adm))
        await measure("admin  GET /sap/admin/finance-requests?status=pending", g("/sap/admin/finance-requests?status=pending&limit=100", adm))
        await measure("admin  GET /sap/admin/refunds?limit=200 (all)", g("/sap/admin/refunds?limit=200", adm))
        await measure("admin  GET /sap/admin/refunds?status=eligible", g("/sap/admin/refunds?status=eligible&limit=100", adm))
        await measure("admin  GET /sap/admin/payments (default page)", g("/sap/admin/payments", adm))
        await measure("admin  GET /sap/admin/payments?status=expired&limit=200", g("/sap/admin/payments?status=expired&limit=200", adm))
        await measure("admin  GET /sap/admin/payments-overview", g("/sap/admin/payments-overview", adm))
        await measure("admin  GET /sap/admin/reconciliation/findings", g("/sap/admin/reconciliation/findings?limit=100", adm))
        await measure("admin  GET /sap/admin/reconciliation/runs", g("/sap/admin/reconciliation/runs", adm))
        await measure("admin  GET /sap/admin/admissions", g("/sap/admin/admissions?status=awaiting_confirmation", adm))
        pid = await H.scalar("select id::text from ams_sap_payments where merchant_order_ref like 'VOL-%' limit 1")
        await measure("admin  GET /sap/admin/payments/{id} (with attempts)", g(f"/sap/admin/payments/{pid}", adm))
        async def profile(label, path, tok):
            STMTS.clear()
            await H.call("GET", path, tok)
            shapes3: dict[str, list] = {}
            for st, ms in STMTS:
                a = shapes3.setdefault(" ".join(st.split())[:110], [0, 0.0])
                a[0] += 1
                a[1] += ms
            print("\nStatements repeated per row on " + label + " (shape, count, total ms):")
            for k, (n, ms) in sorted(shapes3.items(), key=lambda kv: -kv[1][0])[:6]:
                print(f"  {n:>5} x {ms:>6.0f} ms  {k}")
        await profile("GET /sap/admin/refunds?limit=100", "/sap/admin/refunds?limit=100", adm)
        await profile("GET /sap/admin/finance-requests?limit=100", "/sap/admin/finance-requests?limit=100", adm)
        await profile("GET /sap/admin/payments?limit=100", "/sap/admin/payments?limit=100", adm)
        # ── Finance ──
        await measure("finance GET /sap/finance/overview", g("/sap/finance/overview", fin))
        await measure("finance GET /sap/finance/requests?limit=200", g("/sap/finance/requests?limit=200", fin))
        await measure("finance GET /sap/finance/refunds?limit=200", g("/sap/finance/refunds?limit=200", fin))
        await measure("finance GET /sap/finance/payments?limit=200", g("/sap/finance/payments?limit=200", fin))
        rq = await H.scalar("select id::text from ams_sap_finance_requests where status = 'pending' and admission_id is not null limit 1")
        await measure("finance GET /sap/finance/requests/{id} (decision detail)", g(f"/sap/finance/requests/{rq}", fin))
        # ── background work ──
        async def sweep():
            async with H.AsyncSessionLocal() as db:
                return await expiry.sweep(db, 20)
        await measure("worker  expiry sweep (1 cycle, batch 20)", sweep, reps=4)
        eligible = await H.scalar("select count(*) from ams_sap_payments where method = 'online' and not gateway_conclusive and status in ('expired','failed','cancelled') and created_at >= now() - interval '7 days'")
        STMTS.clear()
        t = time.perf_counter()
        res = await reconciliation.run_reconciliation("worker")
        one = (time.perf_counter() - t) * 1000
        REPORT.append((f"worker  ONE reconciliation pass (batch {settings.SAP_RECONCILIATION_BATCH_SIZE}; {eligible} eligible)", one, one, len(STMTS),
                       f"polled={res['counts'].get('polled')} detect/sync included; status={res['status']}"))
        shapes: dict[str, list] = {}
        for st, ms in STMTS:
            k = " ".join(st.split())[:100]
            a = shapes.setdefault(k, [0, 0.0])
            a[0] += 1
            a[1] += ms
        print("\nWhere ONE reconciliation pass spends its time (statement shape, count, total ms):")
        for k, (n, ms) in sorted(shapes.items(), key=lambda kv: -kv[1][1])[:7]:
            print(f"  {n:>6} x  {ms:>8.0f} ms   {k}")
        print(f"  findings after the pass: {await H.scalar('select count(*) from ams_sap_reconciliation_findings')}")
        async def steady():
            return await reconciliation.run_reconciliation("worker")
        await measure("worker  STEADY-STATE pass (findings exist, nothing due to poll)", steady, reps=3)
        STMTS.clear()
        await reconciliation.run_reconciliation("worker")
        shapes2: dict[str, list] = {}
        for st, ms in STMTS:
            a = shapes2.setdefault(" ".join(st.split())[:100], [0, 0.0])
            a[0] += 1
            a[1] += ms
        print("\nWhere a STEADY-STATE pass spends its time (statement shape, count, total ms):")
        for k, (n, ms) in sorted(shapes2.items(), key=lambda kv: -kv[1][1])[:6]:
            print(f"  {n:>6} x  {ms:>8.0f} ms   {k}")
        passes_needed = -(-eligible // settings.SAP_RECONCILIATION_BATCH_SIZE)
        t = time.perf_counter()
        res_f = await reconciliation.run_reconciliation("admin", recheck_after=timedelta(0))
        REPORT.append(("worker  administrator-forced pass (ignores the backoff)", (time.perf_counter() - t) * 1000, (time.perf_counter() - t) * 1000, 0, f"polled={res_f['counts'].get('polled')}"))
        print(f"\ncatch-up arithmetic: {eligible} eligible payments / batch {settings.SAP_RECONCILIATION_BATCH_SIZE} = {passes_needed} passes x {settings.SAP_RECONCILIATION_INTERVAL_SECONDS}s interval = "
              f"{passes_needed * settings.SAP_RECONCILIATION_INTERVAL_SECONDS / 3600:.1f} h to poll each once at the default settings (the backoff then spaces re-polls by age)")
        print(f"\n{'operation':<66}{'p50 ms':>9}{'p95 ms':>9}{'SQL':>6}   slowest statement")
        for label, p50, p95, nq, slow in REPORT:
            print(f"{label:<66}{p50:>9.0f}{p95:>9.0f}{nq:>6}   {slow[:110]}")
        await explain_slowest()
    finally:
        await H.engine.dispose()
        await H.drop_test_database()
        print("\ndisposable database dropped:", H.TEST_DB)


if __name__ == "__main__":
    asyncio.run(main())
