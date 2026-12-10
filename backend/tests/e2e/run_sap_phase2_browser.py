"""Reproducible Playwright run of the SAP Phase 2 workflow, fully self-contained and local.

    cd backend
    ./.venv/Scripts/python.exe -m tests.e2e.run_sap_phase2_browser             # the Phase 2 workflow
    ./.venv/Scripts/python.exe -m tests.e2e.run_sap_phase2_browser --finance   # the Phase 4 Finance & Accounts journeys (dedicated ZZTEST identities)
    ./.venv/Scripts/python.exe -m tests.e2e.run_sap_phase2_browser --admin     # the Phase 5B SAP Administrator queues + student refunded-cycle page
    ./.venv/Scripts/python.exe -m tests.e2e.run_sap_phase2_browser --integration   # AMS-SAP integration: semester mapping, repeat placement, AMS registration gate
    ./.venv/Scripts/python.exe -m tests.e2e.run_sap_phase2_browser --ug-sheet      # UG gradesheet screens: teacher, peer, HOD, Incharge, CoE, 24-hour peer timeout
    ./.venv/Scripts/python.exe -m tests.e2e.run_sap_phase2_browser --ug            # UG professional-year workflow: year assignment, CoE compile/publish, student view
    ./.venv/Scripts/python.exe -m tests.e2e.run_sap_phase2_browser --ug-expansion  # UG moderation committee + grace, VCC internship, non-credit S / US gradesheet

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


async def _seed_integration() -> dict:
    """AMS-SAP academic-integration journeys (`--integration`): a Master's (PG) world with an UNMAPPED student (mapped by the administrator in the browser), a student who
    failed their first semester (4 F, published result; placed as a Repeat student in the browser, then blocked by the AMS registration gate) and a later batch to place into."""
    from tests.test_academic_standing import make_result
    await H.setup_world("PG")
    a = await H.scenario("e6a", with_fee=False, eligible=False)                                  # unmapped, nothing else
    b = await H.scenario("e6b", with_fee=False, eligible=False, map_student=True)               # mapped to its first AMS semester
    await make_result(b["uid"], b["sems"]["odd"], ["F", "F", "F", "F", "A"], cal=b["cal"])      # 4 F in the first semester (limit 3): must repeat
    later = await H.new_calendar("e6_later", 2100)
    r = await H.call("POST", "/sap/admin/batches", b["admin"], json={"programme_id": str(H.W["prog"]), "admission_calendar_id": str(later), "name": f"ZZT-{H.TAG}-e6-later"})
    assert r.status_code == 201, r.text
    await H.sql("update ams_users set date_of_birth = '1998-01-01', gender = 'Female', father_name = 'ZZTEST', address = 'ZZTEST address' where id in (:a, :b)", a=a["uid"], b=b["uid"])      # a complete profile, so the AMS app does not redirect to it
    return {"admin": H.email("adm1"), "pw": H.PW, "a": {"email": H.email("e6a"), "id": str(a["uid"]), "roll": f"ZZ{H.TAG}e6a"[:30]},
            "b": {"email": H.email("e6b"), "id": str(b["uid"]), "roll": f"ZZ{H.TAG}e6b"[:30], "batch": b["batch"]}, "later_batch_name": f"ZZT-{H.TAG}-e6-later", "tag": H.TAG}


async def _seed_ug() -> dict:
    """UG professional-year journey (`--ug`): the world, offering, auto-enrolment and the whole gradesheet chain (API) up to the CoE-finalised sheet are seeded; the browser then
    assigns the year to the unassigned student, and the CoE compiles / publishes, and the students look at their results. s1 passes, s2 misses the practical threshold, s3 is unassigned."""
    from tests import test_ug_workflow as T
    await T.t_a_world()
    for k in ("s1", "s2"):
        assert (await T.api("PUT", f"/ug/students/{T.uid(k)}/professional-year", "adm", json={"professional_year": 1})).status_code == 200
    assert (await T.offer("c1", "c1")).status_code == 201
    assert (await T.api("PATCH", f"/courses/offerings/{T.W['off']['c1']}/status?status=published", "hod1")).status_code == 200
    r = await T.api("POST", "/grading/sheets", "fac1", json={"offering_id": T.W["off"]["c1"]})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    assert (await T.fill(sid, {"s1": ((30, 30, 30), (20, 20)), "s2": ((30, 30, 30), (5, 5))})).status_code == 200
    assert (await T.api("POST", f"/grading/sheets/{sid}/submit", "fac1")).status_code == 200
    await T.finish_chain(sid, {"s1": (100, 100), "s2": (100, 100)}, peer="fac2")
    async with H.AsyncSessionLocal() as db:   # a PhD student: PG/PhD navigation must stay unchanged
        phd = Program(name=f"ZZTEST PhD {H.TAG}", code=f"ZZTUD{H.TAG}"[:20], level="PhD", faculty="Veterinary", duration_years=3, is_active=True)
        db.add(phd)
        await db.commit()
    await T.mk("sphd", UserRole.STUDENT, T.W["d1"], phd.id)
    await H.sql("update ams_users set date_of_birth = '2003-01-01', gender = 'Male', father_name = 'ZZTEST', address = 'ZZTEST address' where id in (:a, :b, :c, :d, :e)", a=T.W["u"]["s1"], b=T.W["u"]["s2"], c=T.W["u"]["s3"], d=T.W["u"]["spg"], e=T.W["u"]["sphd"])
    await H.sql("update ams_users set department_id = null, admission_year = 2025 where id = :a", a=T.W["u"]["s3"])   # UG: college-based, no department needed to be listed
    await T.mk("dean", UserRole.DEAN)          # mandatory moderation: the batch is moderated (API) between the browser compile and publication
    return {"pw": H.PW, "adm": H.email("adm"), "coe": H.email("coe"), "s1": H.email("s1"), "s2": H.email("s2"), "s3": H.email("s3"), "s3_name": "ZZTEST UGs3", "s1_name": "ZZTEST UGs1",
            "s2_name": "ZZTEST UGs2", "offering": T.W["off"]["c1"], "incv": H.email("incv"), "fac2": H.email("fac2"), "fac3": H.email("fac3"), "dean": H.email("dean"),
            "fac2_id": str(T.W["u"]["fac2"]), "fac3_id": str(T.W["u"]["fac3"]), "cal": str(T.W["cal"]), "prog": str(T.W["pa"]),
            "spg": H.email("spg"), "sphd": H.email("sphd"), "s3_roll": f"ZZ{H.TAG}s3"[:30], "s5_roll": f"ZZ{H.TAG}s5"[:30]}


async def _seed_ug_expansion() -> dict:
    """UG expansion journeys (`--ug-expansion`, backend with UG_NONCREDIT_ENABLED + UG_INTERNSHIP_ENABLED): (a) intern i1 completed years 1-4 (one passed course per year,
    calendar X; the 4th Professional moderated + published via API) - the browser forwards, the VCC Director enters S, the CoE compiles and publishes, i1 sees the final
    result; (b) a year-1 batch (calendar Y: credit course gA - s1 passes, s2 has theory 29.5/60 = F) compiled via API - the browser forms the committee, appoints the
    professors, Professor 1 proposes +1 theory grace with the live preview, Professor 2 and the Dean approve, the CoE sees publication refused, recompiles and publishes;
    (c) a non-credit course nc (calendar Z, year 1) - the teacher generates an S / US sheet (no practical fields) and grades it."""
    from tests import test_ug_workflow as T
    from tests import test_ug_academic_rules as A
    from tests import test_ug_expansion as E
    await T.t_a_world()
    await T.mk("dean", UserRole.DEAN)
    await T.mk("vcc", UserRole.VCC_DIRECTOR)
    cx, cy, cz = await H.new_calendar("ugex_x", 2097), T.W["cal"], await H.new_calendar("ugex_z", 2098)
    await T.mk("i1", UserRole.STUDENT, T.W["d1"], T.W["pa"])
    for y in (1, 2, 3, 4):                                                    # nobody else holds a year yet, so only i1 is enrolled in these
        assert (await T.api("PUT", f"/ug/students/{T.uid('i1')}/professional-year", "adm", json={"professional_year": y})).status_code == 200
        await A.mk_course(f"y{y}", 2, 1)
        await A.mk_off(f"y{y}@x", cx, f"y{y}", y)
        await A.run_sheet(f"y{y}@x", {"i1": E.PASS}, student_ids=["i1"])
    await A.compile_(("i1",), cx, 4)
    await T.moderate(cx, T.W["pa"], 4)
    out = await A.compile_(("i1",), cx, 4)
    r = await T.api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": [out["compiled"][0]["result_id"]]})
    assert r.json()["published"], r.text
    for k in ("s1", "s2"):
        assert (await T.api("PUT", f"/ug/students/{T.uid(k)}/professional-year", "adm", json={"professional_year": 1})).status_code == 200
    await A.mk_course("gA", 2, 1)
    await A.mk_off("gA@y", cy, "gA", 1)
    await A.run_sheet("gA@y", {"s1": E.PASS, "s2": E.F295}, student_ids=["s1", "s2"])
    out = await A.compile_(("s1", "s2"), cy, 1)
    assert not out["errors"], out
    await E.mk_course("nc", credit_type="non_credit", th=1, pr=0)
    await A.mk_off("nc@z", cz, "nc", 1)
    await A.mk_course("dl", 2, 1)              # a credit course with no gradesheet: the teacher sets the maxima, creates a draft and deletes it
    await A.mk_off("dl@z", cz, "dl", 1)
    await H.sql("update ams_users set date_of_birth = '2003-01-01', gender = 'Male', father_name = 'ZZTEST', address = 'ZZTEST address' where id in (:a, :b, :c)",
                a=T.W["u"]["s1"], b=T.W["u"]["s2"], c=T.W["u"]["i1"])
    names = {k: f"ZZTEST UG{k}" for k in ("s1", "s2", "i1")}
    return {"pw": H.PW, **{k: H.email(k) for k in ("adm", "coe", "incv", "fac1", "fac2", "fac3", "dean", "vcc", "s1", "s2", "i1")}, "names": names,
            "year_y": (await H.scalar("select academic_year from ams_academic_calendars where id = :c", c=cy)),
            "year_x": (await H.scalar("select academic_year from ams_academic_calendars where id = :c", c=cx)),
            "gA": (await H.scalar("select course_number from ams_courses where id = :c", c=A.W["course"]["gA"])),
            "off_nc": T.W["off"]["nc@z"], "off_dl": T.W["off"]["dl@z"], "off_gA": T.W["off"]["gA@y"], "fac2_id": str(T.W["u"]["fac2"]), "fac3_id": str(T.W["u"]["fac3"]), "prog_id": str(T.W["pa"]), "prog_name": await H.scalar("select name from ams_programs where id = :p", p=T.W["pa"])}


async def _seed_ug_sheet() -> dict:
    """UG gradesheet UI journeys (`--ug-sheet`): the world, two published UG offerings (c1 = the full approval chain, c2 = the 24-hour peer timeout) and two year-1 students; NO gradesheet
    exists - the browser creates them."""
    from tests import test_ug_workflow as T
    await T.t_a_world()
    for k in ("s1", "s2"):
        assert (await T.api("PUT", f"/ug/students/{T.uid(k)}/professional-year", "adm", json={"professional_year": 1})).status_code == 200
    for c in ("c1", "c2"):
        assert (await T.offer(c, c)).status_code == 201
        assert (await T.api("PATCH", f"/courses/offerings/{T.W['off'][c]}/status?status=published", "hod1")).status_code == 200
    return {"pw": H.PW, "off1": T.W["off"]["c1"], "off2": T.W["off"]["c2"], "db": os.environ["DATABASE_URL"],
            **{k: H.email(k) for k in ("fac1", "fac2", "fac3", "hod1", "hod2", "incv", "incf", "coe", "dpgs", "adm", "s1", "s2")}, "s1_name": "ZZTEST UGs1", "s2_name": "ZZTEST UGs2"}


async def main() -> int:
    finance, admin_ui, integration, ug = "--finance" in sys.argv, "--admin" in sys.argv, "--integration" in sys.argv, "--ug" in sys.argv
    ug_sheet = "--ug-sheet" in sys.argv
    ug_exp = "--ug-expansion" in sys.argv
    print(f"SAP {'AMS-SAP integration' if integration else 'Phase 5B administrator UI' if admin_ui else 'Phase 4 Finance' if finance else 'Phase 2'} browser run — disposable database {H.TEST_DB}")
    await H.verify_connection()
    procs: list[subprocess.Popen] = []
    rc = 1
    try:
        for port in (API_PORT, WEB_PORT):
            if not _port_free(port):
                raise SystemExit(f"Port {port} is already in use: refusing to start (and never to drive an already-running stack).")
        if not (FRONTEND_DIR / ".next").exists():
            raise SystemExit("The frontend is not built. Run: cd frontend && NEXT_PUBLIC_API_URL=http://localhost:8001/api/v1 npm run build")
        cfg = await (_seed_ug_expansion() if ug_exp else _seed_ug_sheet() if ug_sheet else _seed_ug() if ug else _seed_integration() if integration else _seed_admin_ui() if admin_ui else _seed_finance() if finance else _seed())
        cfg_path = Path(tempfile.mkdtemp(prefix="sap_e2e_")) / "config.json"
        cfg_path.write_text(json.dumps(cfg))
        env = {**os.environ, "DATABASE_URL": os.environ["DATABASE_URL"], "ENVIRONMENT": "development", "SAP_PAYMENT_GATEWAY": "simulator",
               "SAP_FRONTEND_URL": f"http://localhost:{WEB_PORT}", "SAP_PUBLIC_API_URL": f"http://localhost:{API_PORT}",
               **({"SAP_STANDING_ENFORCED": "true", "SAP_REGISTRATION_GATE_ENABLED": "true"} if integration else {}),
               **({"UG_NONCREDIT_ENABLED": "true", "UG_INTERNSHIP_ENABLED": "true"} if ug_exp else {})}      # this process only; no environment file is touched
        procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(API_PORT)], cwd=BACKEND_DIR, env=env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        _wait(f"http://127.0.0.1:{API_PORT}/docs")
        npx = "npx.cmd" if os.name == "nt" else "npx"
        procs.append(subprocess.Popen([npx, "next", "start", "-p", str(WEB_PORT)], cwd=FRONTEND_DIR, env={**os.environ},
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        _wait(f"http://localhost:{WEB_PORT}/sap/login")
        r = subprocess.run([sys.executable, "-m", "tests.e2e.ug_expansion_browser" if ug_exp else "tests.e2e.ug_gradesheet_browser" if ug_sheet else "tests.e2e.ug_browser" if ug else "tests.e2e.sap_integration_browser" if integration else "tests.e2e.sap_phase5_admin_browser" if admin_ui else "tests.e2e.sap_phase4_finance_browser" if finance else "tests.e2e.sap_phase2_browser"], cwd=BACKEND_DIR, env={**env, "SAP_E2E_CONFIG": str(cfg_path)})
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
