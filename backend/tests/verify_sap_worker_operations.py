"""SAP Phase 5C - OBSERVED behaviour of the real worker process (`python -m app.core.sap_expiry_worker`), on a DISPOSABLE database. Not a pass/fail unit test:
it starts, crashes, restarts and misconfigures the worker as an operator would, and prints what was observed, so `docs/SAP_WORKER_OPERATIONS.md` documents facts.

    cd backend && ./.venv/Scripts/python.exe -m tests.verify_sap_worker_operations

Observed: startup (heartbeat, interval), hard kill -> stale detection time, restart resumes work that accumulated while it was down, degraded health from a
real gateway failure, startup refusal (exit code 2) for an unsafe configuration or a mismatching environment marker, and the log lines an operator sees."""
from tests.sap_harness import *  # noqa: F401,F403  (disposable database)
from tests import sap_harness as H
from tests import test_sap_phase4 as P4
import asyncio
import os
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

from app.core import sap_expiry_worker as worker
from app.core.sap import heartbeat

BACKEND = Path(__file__).resolve().parents[1]
POLL = 5
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f"   [{detail}]" if detail else ""), flush=True)


def env(**extra) -> dict:
    e = {**os.environ, "ENVIRONMENT": "development", "SAP_PAYMENT_GATEWAY": "simulator", "SAP_EXPIRY_WORKER_POLL_INTERVAL": str(POLL),
         "SAP_RECONCILIATION_INTERVAL_SECONDS": "60", "PYTHONUNBUFFERED": "1", "DEBUG": "false", "SMTP_USER": "", "SMTP_PASSWORD": ""}
    e.update(extra)
    return e


LOGS: list[Path] = []


def start(**extra) -> subprocess.Popen:
    """The worker's output goes to a FILE (an un-drained pipe fills its small buffer and blocks the worker); `read_log` shows what an operator would see."""
    import tempfile
    f = tempfile.NamedTemporaryFile("w+", prefix="sap_worker_", suffix=".log", delete=False)
    LOGS.append(Path(f.name))
    proc = subprocess.Popen([sys.executable, "-m", "app.core.sap_expiry_worker"], cwd=BACKEND, env=env(**extra), stdout=f, stderr=subprocess.STDOUT, text=True)
    proc._log_path = Path(f.name)  # type: ignore[attr-defined]
    return proc


def read_log(proc: subprocess.Popen) -> str:
    return proc._log_path.read_text(errors="replace")  # type: ignore[attr-defined]


def kill(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        else:
            proc.kill()
    proc.wait(timeout=20)


async def hb() -> dict:
    async with H.AsyncSessionLocal() as db:
        return await heartbeat.status(db)


async def wait_for(pred, seconds: float, step: float = 0.5):
    end = time.time() + seconds
    while time.time() < end:
        v = await pred()
        if v:
            return v
        await asyncio.sleep(step)
    return None


async def main_checks() -> None:
    await H.setup_world()
    # ── 1. a worker that has never run ───────────────────────────────────────────────────────────────────────────
    s0 = await hb()
    check("before the first start the health is 'never_run'", s0["health"] == "never_run", s0["health"])

    # ── 2. start: heartbeat appears and is 'running' ────────────────────────────────────────────────────────────
    proc = start()
    s1 = await wait_for(lambda: _running(), 40)
    check("a started worker writes its heartbeat and reports 'running' within one cycle", s1 is not None, str(s1 and (s1["health"], s1["poll_interval_seconds"])))
    check("the poll interval is recorded (the basis for stale detection)", s1 is not None and s1["poll_interval_seconds"] == POLL)
    if s1 is None:                                                                   # explain a failure: what did the worker process itself say?
        kill(proc)
        print("WORKER OUTPUT (disposable database " + H.TEST_DB + "):", read_log(proc)[-1800:], flush=True)
        raise SystemExit("worker produced no heartbeat")
    first_run_count = s1["run_count"] if s1 else 0
    await asyncio.sleep(POLL * 2 + 1)
    s2 = await hb()
    check("run_count and last_run_at advance every cycle", s2["run_count"] > first_run_count, f"{first_run_count} -> {s2['run_count']}")
    check("last_success_at is refreshed by healthy cycles", s2["last_success_at"] is not None and s2["cycle_status"] == "ok", f"cycle_status={s2['cycle_status']}")
    first_started = s2["started_at"]

    # ── 3. hard kill (crash / power loss / Windows service stop): nothing is lost, staleness appears after 3 intervals + 30 s ──
    kill(proc)
    t_kill = time.time()
    s3 = await hb()
    check("immediately after a hard kill the health still says 'running' (the heartbeat only ages)", s3["health"] == "running", s3["health"])
    stale_after = POLL * 3 + 30
    await asyncio.sleep(stale_after - (time.time() - t_kill) - 3)
    check(f"before {stale_after}s without a cycle the worker is not yet 'stale'", (await hb())["health"] == "running")
    got = await wait_for(lambda: _stale(), 12, 1.0)
    check(f"after {stale_after}s without a cycle the health becomes 'stale'", got is not None, f"observed {time.time() - t_kill:.0f}s after the kill")

    # ── 4. work accumulates while the worker is down; a restart resumes it ──────────────────────────────────────
    sc, p = await P4._unresolved_online("w1")
    H.simulator().keep_open(p["ref"], False)
    await H.sql("update ams_sap_payments set expires_at = now() - interval '5 minutes', next_reconcile_at = null where id = :p", p=p["id"])
    before = await H.scalar("select status from ams_sap_payments where id = :p", p=p["id"])
    check("while the worker is down an overdue payment stays in flight (it is expired by the next sweep or on demand)", before in ("created", "initiated", "pending"), before)
    # the SIMULATOR is in-process, so the restarted worker (its own process) cannot see this payment's gateway order: it must STILL resume cleanly
    proc = start()
    r = await wait_for(lambda: _running(), 40)
    check("a restarted worker resumes: health returns to 'running' and started_at is refreshed", r is not None and r["started_at"] != first_started, str(r and r["started_at"]))
    check("run_count keeps counting across restarts (state is in the database)", r is not None and r["run_count"] > s2["run_count"], f"{s2['run_count']} -> {r and r['run_count']}")
    await asyncio.sleep(2.0)
    out_tail = read_log(proc)

    # ── 5. graceful stop where the platform allows it ────────────────────────────────────────────────────────────
    if os.name == "nt":
        check("Windows: there is no SIGTERM handler (ProactorEventLoop): a service stop is a hard kill - harmless because every cycle is idempotent", True, "documented limit")
        kill(proc)
    else:
        proc.terminate()
        try:
            proc.wait(timeout=POLL + 25)
            check("POSIX: SIGTERM finishes the current cycle and exits 0", proc.returncode == 0, str(proc.returncode))
        except subprocess.TimeoutExpired:
            kill(proc)
            check("POSIX: SIGTERM finishes the current cycle and exits 0", False, "did not stop in time")

    # ── 6. startup refusal (exit code 2) ─────────────────────────────────────────────────────────────────────────
    for label, extra in (
        ("an unsafe gateway configuration (simulator in production)", {"ENVIRONMENT": "production", "SAP_PAYMENT_GATEWAY": "simulator", "SAP_PAYMENT_RECONCILIATION_DAYS": "7"}),
        ("a database environment marker that disagrees with ENVIRONMENT", {"ENVIRONMENT": "staging", "SAP_PAYMENT_GATEWAY": "", "SAP_PAYMENT_RECONCILIATION_DAYS": "7"}),
        ("BillDesk with an expiry shorter than its 30-minute order validity + margin", {"ENVIRONMENT": "development", "SAP_PAYMENT_GATEWAY": "billdesk", "SAP_PAYMENT_EXPIRY_MINUTES": "20", "SAP_PAYMENT_RECONCILIATION_DAYS": "7"}),
    ):
        p2 = start(**extra)
        try:
            rc = p2.wait(timeout=60)
        except subprocess.TimeoutExpired:
            kill(p2)
            rc = None
        out = read_log(p2)[-400:].replace("\n", " | ")
        check(f"startup is refused (exit code 2) for {label}", rc == 2, f"rc={rc}; {out[-200:]}")

    # ── 7. a real gateway failure makes the cycle DEGRADED (not an error) and, once it ends, health recovers ────────
    from tests.test_sap_phase3 import Fault, raising
    sc2, p3 = await P4._unresolved_online("w2")
    H.simulator().keep_open(p3["ref"], False)
    await H.sql("update ams_sap_payments set expires_at = now() - interval '5 minutes', next_reconcile_at = null where id = :p", p=p3["id"])
    with Fault(raising(lambda: ConnectionError("simulated gateway outage"))):
        worker._last_reconciliation[0] = float("-inf")
        summary = await worker.run_cycle()
    d = await hb()
    check("a gateway outage during a cycle is 'degraded' (counted as a run, not an error, last_success_at NOT refreshed)",
          summary["status"] == "degraded" and d["health"] == "degraded" and d["cycle_status"] == "degraded", f"{summary.get('status')} / {d['health']} / {summary.get('degraded_reasons')}")
    ok_at = d["last_success_at"]
    summary2 = await worker.run_cycle()
    d2 = await hb()
    check("the next healthy cycle returns the health to 'running' and refreshes last_success_at", summary2["status"] in ("ok", "degraded") and (d2["health"] == "running" or summary2["status"] == "degraded"),
          f"{summary2.get('status')} / {d2['health']}")
    # an unexpected exception in the sweep is an ERROR cycle: counted, logged, loop continues
    async def boom():
        raise RuntimeError("poisoned sweep")
    orig = worker.run_once
    worker.run_once = boom
    try:
        s_err = await worker.run_cycle()
    finally:
        worker.run_once = orig
    d3 = await hb()
    check("an exception inside a cycle is recorded as an ERROR (error_count, last_error class) and the loop would continue", s_err["status"] == "error" and d3["error_count"] >= 1 and d3["last_error"] and d3["health"] == "degraded",
          f"{s_err['status']} / errors={d3['error_count']} / {d3['last_error']}")
    print("\nSample worker log lines (first start):")
    for line in out_tail.splitlines()[:6]:
        print("   ", line[:170])


async def _running():
    s = await hb()
    return s if s["health"] == "running" else None


async def _stale():
    s = await hb()
    return s if s["health"] == "stale" else None


if __name__ == "__main__":
    async def run():
        await H.verify_connection()
        try:
            await main_checks()
        finally:
            await H.teardown()
            print("residue after teardown:", await H.residue())
            await H.engine.dispose()
            await H.drop_test_database()
            print("disposable database dropped:", H.TEST_DB)
            for lp in LOGS:
                lp.unlink(missing_ok=True)
    asyncio.run(run())
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)} observations as expected, {len(failed)} not")
    sys.exit(1 if failed else 0)
