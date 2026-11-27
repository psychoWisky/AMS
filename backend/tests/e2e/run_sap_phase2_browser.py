"""Reproducible Playwright run of the SAP Phase 2 workflow, fully self-contained and local.

    cd backend
    ./.venv/Scripts/python.exe -m tests.e2e.run_sap_phase2_browser             # the Phase 2 workflow
    ./.venv/Scripts/python.exe -m tests.e2e.run_sap_phase2_browser --finance   # the Phase 4 Finance & Accounts journeys (dedicated ZZTEST identities)
    ./.venv/Scripts/python.exe -m tests.e2e.run_sap_phase2_browser --admin     # the Phase 5B SAP Administrator queues + student refunded-cycle page

What it does (and refuses to do):
  * creates a DISPOSABLE database (tests/sap_harness.py: loopback only, cloned from the local development schema, dropped at the end) and
    seeds synthetic `zztest_sp2_` accounts into it — it never uses the development database;
  * starts the FastAPI backend on 127.0.0.1:8001 (ENVIRONMENT=development, simulator gateway) and the built Next.js frontend on :3000, both
    pointed at that database, and refuses to run if either port is already taken (so it can never drive somebody's running stack);
  * runs tests/e2e/sap_phase2_browser.py (real Chromium), then stops both servers and tears everything down.

Prerequisites (one-off): the backend venv has `playwright` + a Chromium (`playwright install chromium`), and the frontend was built with the
API URL it will talk to:  cd frontend && NEXT_PUBLIC_API_URL=http://localhost:8001/api/v1 npm run build
Exit code 0 only when every browser check passed."""
from tests.sap_harness import *  # noqa: F401,F403  (creates + verifies the disposable database before anything else)
from tests import sap_harness as H
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
FRONTEND_DIR = BACKEND_DIR.parent / "frontend"
API_PORT, WEB_PORT = 8001, 3000


def _port_free(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) != 0


def _wait(url: str, seconds: int = 120) -> None:
    end = time.time() + seconds
    while time.time() < end:
        try:
            urllib.request.urlopen(url, timeout=3)
            return
        except Exception:  # noqa: BLE001
            time.sleep(1)
    raise RuntimeError(f"{url} did not come up in {seconds}s")


def _kill(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        else:
            proc.terminate()


async def _seed() -> dict:
    await H.setup_world()
    sc = await H.scenario("e2ea", open_window=False, eligible=False, fee="15000.00")
    s2 = await H.add_student(sc, "e2eb", eligible=False)
    return {"admin": H.email("adm1"), "admin2": H.email("adm2"), "stud1": H.email("e2ea"), "stud2": H.email("e2eb"), "pw": H.PW,
            "window_name": "ZZTEST window e2ea", "stud1_name": "ZZTEST SP2e2ea", "stud2_name": "ZZTEST SP2e2eb",
            "stud1_id": str(sc["uid"]), "stud2_id": str(s2["uid"]), "window_id": sc["window"], "tag": H.TAG}


async def _seed_finance() -> dict:
    """SAP Phase 4 Finance journeys (`--finance`): one Finance account, one SAP Administrator, three students with a payable fee. Payments, refunds and
    Finance requests are created later through the running stack (its simulator gateway lives in that process)."""
    await H.setup_world()
    await H.finance_token()
    students = {}
    for key in ("e4a", "e4b", "e4c"):
        sc = await H.scenario(key, fee="9000.00")
        await H.to_payable(sc)
        prog, batch = (await H.sql("select p.name, b.name from ams_sap_student_profiles sp join ams_programs p on p.id = sp.programme_id "
                                   "join ams_sap_batches b on b.id = sp.batch_id where sp.student_id = :u", u=sc["uid"])).one()
        students[key] = {"email": H.email(key), "name": f"ZZTEST SP2{key}", "obligation": sc["obligation"], "admission": sc["admission"], "programme": prog, "batch": batch}
    return {"admin": H.email("adm1"), "finance": H.email("fin1"), "pw": H.PW, "students": students, "tag": H.TAG}


async def _seed_admin_ui() -> dict:
    """SAP Phase 5B administrator-UI journeys (`--admin`): one SAP Administrator, one Finance account and eight students with a payable fee (the last two only fill the queues beyond one page) (expiry, cancellation,
    refund decision, refund withdrawal, reopening with Finance clearance, and a student whose refunded admission was reopened). Payments, refunds and requests
    are created through the running stack by the script (its simulator gateway lives in that process)."""
    await H.setup_world()
    await H.finance_token()
    students = {}
    for key in ("e5a", "e5b", "e5c", "e5d", "e5e", "e5f", "e5g", "e5h"):
        sc = await H.scenario(key, fee="9000.00")
        await H.to_payable(sc)
        students[key] = {"email": H.email(key), "name": f"ZZTEST SP2{key}", "obligation": sc["obligation"], "admission": sc["admission"]}
    return {"admin": H.email("adm1"), "finance": H.email("fin1"), "pw": H.PW, "students": students, "tag": H.TAG}


async def main() -> int:
    finance, admin_ui = "--finance" in sys.argv, "--admin" in sys.argv
    print(f"SAP {'Phase 5B administrator UI' if admin_ui else 'Phase 4 Finance' if finance else 'Phase 2'} browser run — disposable database {H.TEST_DB}")
    await H.verify_connection()
    procs: list[subprocess.Popen] = []
    rc = 1
    try:
        for port in (API_PORT, WEB_PORT):
            if not _port_free(port):
                raise SystemExit(f"Port {port} is already in use: refusing to start (and never to drive an already-running stack).")
        if not (FRONTEND_DIR / ".next").exists():
            raise SystemExit("The frontend is not built. Run: cd frontend && NEXT_PUBLIC_API_URL=http://localhost:8001/api/v1 npm run build")
        cfg = await (_seed_admin_ui() if admin_ui else _seed_finance() if finance else _seed())
        cfg_path = Path(tempfile.mkdtemp(prefix="sap_e2e_")) / "config.json"
        cfg_path.write_text(json.dumps(cfg))
        env = {**os.environ, "DATABASE_URL": os.environ["DATABASE_URL"], "ENVIRONMENT": "development", "SAP_PAYMENT_GATEWAY": "simulator",
               "SAP_FRONTEND_URL": f"http://localhost:{WEB_PORT}", "SAP_PUBLIC_API_URL": f"http://localhost:{API_PORT}"}
        procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(API_PORT)], cwd=BACKEND_DIR, env=env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        _wait(f"http://127.0.0.1:{API_PORT}/docs")
        npx = "npx.cmd" if os.name == "nt" else "npx"
        procs.append(subprocess.Popen([npx, "next", "start", "-p", str(WEB_PORT)], cwd=FRONTEND_DIR, env={**os.environ},
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        _wait(f"http://localhost:{WEB_PORT}/sap/login")
        r = subprocess.run([sys.executable, "-m", "tests.e2e.sap_phase5_admin_browser" if admin_ui else "tests.e2e.sap_phase4_finance_browser" if finance else "tests.e2e.sap_phase2_browser"], cwd=BACKEND_DIR, env={**env, "SAP_E2E_CONFIG": str(cfg_path)})
        rc = r.returncode
    finally:
        for p in procs:
            _kill(p)
        time.sleep(2)
        await H.teardown()
        print("residue after teardown:", await H.residue())
        await H.engine.dispose()
        await H.drop_test_database()
        print("disposable database dropped:", H.TEST_DB)
    return rc


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
