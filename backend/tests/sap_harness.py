"""Shared harness for the SAP Phase 2 test scripts (not itself a test).

SAFETY MODEL (fails closed, no reliance on `.env`):
  * every test process creates its OWN disposable database `ams_sap_test_<tag>` as a clone (`CREATE DATABASE ... TEMPLATE`) of the local
    development database's SCHEMA (so it has every migration, trigger and enum), points the application at it BEFORE the app is imported,
    and drops it when the process ends;
  * the loopback/dedicated-name check (`tests.sap_target_guard.assert_safe_target`) runs before any test connection and again against the
    live connection (`current_database()`, `inet_server_addr()`); a `.env` pointing at `ams_db` or a remote host is never a test target;
  * the process refuses to run unless ENVIRONMENT is development or test;
  * teardown respects foreign keys and normal constraints (the only deletion bypass is the explicit, transaction-local `sap.allow_purge`
    maintenance setting that the append-only triggers define) — `session_replication_role` is never used.
The template database must be idle (PostgreSQL requirement for cloning); if it is not, the run aborts with a clear message.

Drives the REAL FastAPI app through `httpx.ASGITransport` with real endpoints, real JWT SAP sessions (via /sap/auth/*/login), real PostgreSQL
and real triggers. Every row is prefixed (`zztest_sp2_` users, `ZZT…` programme/college codes, `ZZTEST SP2` calendars). The simulated payment
gateway is enabled for these processes (`SAP_PAYMENT_GATEWAY=simulator`)."""
import os
import sys
import uuid
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

os.environ["SAP_PAYMENT_GATEWAY"] = "simulator"
os.environ["SMTP_USER"] = ""
os.environ["SMTP_PASSWORD"] = ""
for _k in ("BILLDESK_MERCHANT_ID", "BILLDESK_CLIENT_ID", "BILLDESK_KEY_ID", "BILLDESK_ENCRYPTION_PASSWORD", "BILLDESK_SIGNING_PASSWORD"):
    os.environ[_k] = ""                                      # tests never use real BillDesk credentials (an unconfigured adapter fails closed; mocks inject their own)

import asyncio  # noqa: E402
import atexit  # noqa: E402

import asyncpg  # noqa: E402
from dotenv import dotenv_values  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from tests.sap_target_guard import TEST_DB_PREFIX, assert_safe_target, assert_safe_template  # noqa: E402

TAG = uuid.uuid4().hex[:6]
TEST_DB = f"{TEST_DB_PREFIX}{TAG}"


def _source_url() -> str:
    """Where the schema is cloned FROM (read-only use): the configured local development database. Never a test target."""
    url = os.environ.get("SAP_TEST_TEMPLATE_URL") or os.environ.get("DATABASE_URL") or dotenv_values(BACKEND_DIR / ".env").get("DATABASE_URL")
    if not url:
        raise RuntimeError("No DATABASE_URL to clone the test schema from.")
    return url


def _asyncpg_dsn(u) -> str:
    return u.set(drivername="postgresql").render_as_string(hide_password=False)


async def _create_test_database(src_url: str) -> str:
    src = make_url(src_url)
    template = assert_safe_template(src_url)
    test_url = src.set(database=TEST_DB).render_as_string(hide_password=False)
    admin = src.set(database="postgres")
    conn = await asyncpg.connect(_asyncpg_dsn(admin))
    try:
        addr = await conn.fetchval("select host(inet_server_addr())")
        if addr not in (None, "127.0.0.1", "::1"):                       # None = unix socket
            raise RuntimeError(f"Refusing to create a test database on server {addr}.")
        assert TEST_DB.startswith(TEST_DB_PREFIX)
        await conn.execute(f'CREATE DATABASE "{TEST_DB}" TEMPLATE "{template}"')
    except asyncpg.ObjectInUseError as e:
        raise RuntimeError(f"Cannot clone {template!r}: it has other connections. Close them (psql, apps, IDE DB panes) and retry. ({e})") from e
    finally:
        await conn.close()
    return test_url


_DROPPED = [False]


def alembic_head() -> str:
    """The head revision of the migration scripts. The SAP chain ends at 0065 but other work (0066+) follows it, so a migration test that says "back at the head"
    must ask the scripts instead of hard-coding the last SAP revision."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    return ScriptDirectory.from_config(Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))).get_current_head()


async def drop_test_database() -> None:
    admin = make_url(_source_url()).set(database="postgres")
    conn = await asyncpg.connect(_asyncpg_dsn(admin))
    try:
        assert TEST_DB.startswith(TEST_DB_PREFIX)
        await conn.execute(f'DROP DATABASE IF EXISTS "{TEST_DB}" WITH (FORCE)')
        _DROPPED[0] = True
    finally:
        await conn.close()


def _drop_at_exit() -> None:
    """Safety net for a crashed run (the normal path drops the database in `main`). A subprocess is used because an event loop cannot be
    started reliably during interpreter shutdown."""
    if _DROPPED[0]:
        return
    import subprocess
    code = ("import asyncio, asyncpg, sys\n"
            "async def m():\n"
            "    c = await asyncpg.connect(sys.argv[1])\n"
            "    assert sys.argv[2].startswith(sys.argv[3])\n"
            "    await c.execute('DROP DATABASE IF EXISTS \"%s\" WITH (FORCE)' % sys.argv[2])\n"
            "    await c.close()\n"
            "asyncio.run(m())\n")
    admin = make_url(_source_url()).set(database="postgres")
    try:
        subprocess.run([sys.executable, "-c", code, _asyncpg_dsn(admin), TEST_DB, TEST_DB_PREFIX], timeout=60, capture_output=True)
    except Exception:  # noqa: BLE001
        pass


_SRC = _source_url()
_TEST_URL = asyncio.run(_create_test_database(_SRC))
atexit.register(_drop_at_exit)
os.environ["DATABASE_URL"] = make_url(_TEST_URL).set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)
assert_safe_target(os.environ["DATABASE_URL"])                              # before anything connects


def _upgrade_clone_to_head() -> None:
    """The clone carries whatever revision the local development database is at; bring the DISPOSABLE clone to the repository's head so the
    tests exercise the current schema without the development database itself ever being migrated (a no-op when it is already current)."""
    import subprocess
    r = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], capture_output=True, text=True, cwd=BACKEND_DIR,
                       env={**os.environ, "SMTP_USER": "", "SMTP_PASSWORD": ""}, timeout=900)
    if r.returncode != 0:
        raise RuntimeError("could not bring the disposable test database to the migration head: " + (r.stdout + r.stderr)[-1500:])


_upgrade_clone_to_head()

import asyncio  # noqa: E402,F811
import io  # noqa: E402
import logging  # noqa: E402
import shutil  # noqa: E402
from datetime import date, datetime, timezone  # noqa: E402

import httpx  # noqa: E402
from pypdf import PdfWriter  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.db.base import AsyncSessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models.academic import AcademicCalendar, Semester  # noqa: E402
from app.models.user import DEAN_ROLES, College, CollegeProgram, Program, User, UserRole, UserRoleAssignment  # noqa: E402

assert settings.DATABASE_URL == os.environ["DATABASE_URL"], "the application is not using the dedicated test database"
assert settings.ENVIRONMENT in ("development", "test"), f"SAP tests refuse to run with ENVIRONMENT={settings.ENVIRONMENT!r}"
assert_safe_target(settings.DATABASE_URL)

engine.echo = False
logging.disable(logging.CRITICAL)

PFX = "zztest_sp2_"
PW = "ZZTestPassw0rd1"
_PWH = hash_password(PW)
T0 = datetime.now(timezone.utc)

U: dict[str, uuid.UUID] = {}
TOKENS: dict[str, str] = {}
W: dict = {}
_CAL_N = [0]


class Results:
    def __init__(self):
        self.passed: list[str] = []
        self.failed: list[tuple[str, str]] = []

    def record(self, name, ok, detail=""):
        (self.passed if ok else self.failed).append(name if ok else (name, detail))
        print(("PASS: " if ok else "FAIL: ") + name + ("" if ok else f" — {detail}"), flush=True)


RESULTS = Results()


async def run(name, fn):
    try:
        await fn()
        RESULTS.record(name, True)
    except BaseException as e:  # noqa: BLE001
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        import traceback
        RESULTS.record(name, False, f"{type(e).__name__}: {str(e)[:600]} @ {traceback.extract_tb(e.__traceback__)[-1].lineno}")


async def call(method: str, url: str, token=None, **kw) -> httpx.Response:
    headers = dict(kw.pop("headers", {}) or {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=60) as c:
        return await c.request(method, url if url.startswith("/api/") or url == "/health" else f"/api/v1{url}", headers=headers, **kw)


def pdf(label: str = "x") -> bytes:
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.add_metadata({"/Title": f"{label}-{uuid.uuid4().hex}"})
    b = io.BytesIO()
    w.write(b)
    return b.getvalue()


def pdf_file(label="x", name="form.pdf"):
    return {"file": (name, pdf(label), "application/pdf")}


def email(key: str) -> str:
    return f"{PFX}{TAG}_{key}@example.com"


async def mk_user(key: str, role=UserRole.STUDENT, *, program_id=None, college_id=None, must_change=False) -> uuid.UUID:
    async with AsyncSessionLocal() as db:
        u = User(email=email(key), first_name="ZZTEST", last_name=f"SP2{key}", role=role, is_active=True, is_verified=True, hashed_password=_PWH,
                 must_change_password=must_change, program_id=program_id, college_id=college_id,
                 student_roll=f"ZZ{TAG}{key}"[:30] if role == UserRole.STUDENT else None)
        db.add(u)
        await db.flush()
        college = None
        if role in DEAN_ROLES:      # a Dean role needs its college (migration 0088)
            college = College(name=f"ZZTEST Dean College {key}", code=f"ZZTCD{uuid.uuid4().hex[:10]}")
            db.add(college)
            await db.flush()
        db.add(UserRoleAssignment(user_id=u.id, role=role, department_id=None, college_id=college.id if college else None))
        await db.commit()
        U[key] = u.id
        return u.id


async def login(key: str, portal: str) -> str:
    r = await call("POST", f"/sap/auth/{portal}/login", None, json={"email": email(key), "password": PW})
    assert r.status_code == 200, (key, portal, r.status_code, r.text[:200])
    TOKENS[f"{portal}:{key}"] = r.json()["access_token"]
    return TOKENS[f"{portal}:{key}"]


async def admin_token(key="adm1") -> str:
    if key not in U:
        await mk_user(key, UserRole.SAP_ADMIN)
    return TOKENS.get(f"admin:{key}") or await login(key, "admin")


async def finance_token(key="fin1") -> str:
    """The (single) Finance & Accounts account of the disposable database, created on first use."""
    if key not in U:
        await mk_user(key, UserRole.SAP_FINANCE)
    return TOKENS.get(f"finance:{key}") or await login(key, "finance")


async def finance_request(sc, kind: str, *, remark="please review", payment_id=None, admission_id=None, decision=None, decision_remark=None) -> str:
    """SAP Admin raises a Finance request (and, with `decision`, Finance decides it). Returns the request id."""
    body = {"kind": kind, "remark": remark}
    if payment_id:
        body["payment_id"] = str(payment_id)
    if admission_id:
        body["admission_id"] = str(admission_id)
    r = await call("POST", "/sap/admin/finance-requests", sc["admin"], json=body)
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    if decision:
        d = await call("POST", f"/sap/finance/requests/{rid}/decision", await finance_token(), json={"decision": decision, "remark": decision_remark})
        assert d.status_code == 200, d.text
    return rid


async def student_token(key: str) -> str:
    return TOKENS.get(f"student:{key}") or await login(key, "student")


async def sql(stmt: str, **params):
    async with AsyncSessionLocal() as db:
        r = await db.execute(text(stmt), params)
        await db.commit()
        return r


async def scalar(stmt: str, **params):
    async with AsyncSessionLocal() as db:
        return (await db.execute(text(stmt), params)).scalar_one_or_none()


async def new_calendar(label="cal", year: int = 2099) -> uuid.UUID:
    """A calendar starting on 1 January of `year` (batches admitted in a later year need a calendar with a later year)."""
    _CAL_N[0] += 1
    async with AsyncSessionLocal() as db:
        c = AcademicCalendar(name=f"ZZTEST SP2 {TAG}-{_CAL_N[0]} {label}", academic_year=f"{year}-{_CAL_N[0]:02d}", start_date=date(year, 1, 1), end_date=date(year, 12, 31), status="active")
        db.add(c)
        await db.commit()
        return c.id


async def new_semesters(cal_id, year: int = 2099) -> dict:
    """An odd (first term of a year) and an even (second term) AMS semester inside calendar `cal_id`."""
    async with AsyncSessionLocal() as db:
        odd = Semester(calendar_id=cal_id, name="Semester I", sem_type="odd", start_date=date(year, 1, 1), end_date=date(year, 6, 30))
        even = Semester(calendar_id=cal_id, name="Semester II", sem_type="even", start_date=date(year, 7, 1), end_date=date(year, 12, 31))
        db.add_all([odd, even])
        await db.commit()
        return {"odd": odd.id, "even": even.id}


async def setup_world(level: str = "UG") -> None:
    """Programmes A (offered by the college) and B, a college, two administrators, the shared fee component and an ACTIVE 4-term
    structure for programme A (Year 1: terms 1-2, Year 2: terms 3-4, the last final)."""
    async with AsyncSessionLocal() as db:
        col = College(name=f"ZZTEST College {TAG}", code=f"ZZTC{TAG}"[:20])
        pa = Program(name=f"ZZTEST Programme A {TAG}", code=f"ZZTA{TAG}"[:20], level=level, duration_years=2, is_active=True)
        pb = Program(name=f"ZZTEST Programme B {TAG}", code=f"ZZTB{TAG}"[:20], level="UG", duration_years=2, is_active=True)
        db.add_all([col, pa, pb])
        await db.flush()
        db.add(CollegeProgram(college_id=col.id, program_id=pa.id))
        await db.commit()
        W.update(college=col.id, prog=pa.id, prog_b=pb.id, level=level)
    await mk_user("adm1", UserRole.SAP_ADMIN)
    await mk_user("adm2", UserRole.SAP_ADMIN)
    a = await admin_token("adm1")
    terms = [
        {"sequence_no": 1, "year_no": 1, "term_in_year": 1, "label": "Y1 S1"}, {"sequence_no": 2, "year_no": 1, "term_in_year": 2, "label": "Y1 S2"},
        {"sequence_no": 3, "year_no": 2, "term_in_year": 1, "label": "Y2 S1"}, {"sequence_no": 4, "year_no": 2, "term_in_year": 2, "label": "Y2 S2", "is_final": True},
    ]
    r = await call("POST", "/sap/admin/programme-structures", a, json={"programme_id": str(W["prog"]), "name": "ZZTEST structure", "terms": terms})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    r = await call("POST", f"/sap/admin/programme-structures/{sid}/activate", a)
    assert r.status_code == 200, r.text
    W["structure"] = sid
    W["terms"] = [t["id"] for t in r.json()["terms"]]
    r = await call("POST", "/sap/admin/fee-components", a, json={"code": f"ZZT{TAG}".upper(), "name": "ZZTEST tuition"})
    assert r.status_code == 201, r.text
    W["component"] = r.json()["id"]


async def scenario(key: str, *, open_window=True, eligible=True, fee="12000.00", target=1, with_fee=True, map_student=False, cal_year: int = 2099) -> dict:
    """An independent scenario: its own admission calendar, batch, student (assigned to term 1), window (target = terms[`target`]),
    eligibility and active fee structure — so scenarios never interfere with each other and can run concurrently."""
    a = await admin_token("adm1")
    cal = await new_calendar(key, cal_year)
    sems = await new_semesters(cal, cal_year) if W.get("level") in ("PG", "PhD") else {}
    win_sem = sems.get("odd" if target % 2 == 0 else "even")               # terms alternate odd / even in the harness structure (Y1 S1, Y1 S2, Y2 S1, Y2 S2)
    uid = await mk_user(key, UserRole.STUDENT, program_id=W["prog"], college_id=W["college"])
    r = await call("POST", "/sap/admin/batches", a, json={"programme_id": str(W["prog"]), "admission_calendar_id": str(cal), "name": f"ZZT-{TAG}-{key}"})
    assert r.status_code == 201, r.text
    batch = r.json()["id"]
    r = await call("POST", "/sap/admin/students/assignments/confirm", a, json={
        "items": [{"student_id": str(uid)}], "batch_id": batch, "structure_id": W["structure"], "term_id": W["terms"][0],
        **({"ams_semester_id": str(sems["odd"])} if map_student and sems else {})})
    assert r.status_code == 200 and r.json()["ok_count"] == 1, r.text
    r = await call("POST", "/sap/admin/windows", a, json={
        "name": f"ZZTEST window {key}", "college_id": str(W["college"]), "programme_id": str(W["prog"]), "calendar_id": str(cal),
        "batch_id": batch, "target_term_id": W["terms"][target], **({"ams_semester_id": str(win_sem)} if win_sem else {})})
    assert r.status_code == 201, r.text
    win = r.json()["id"]
    if open_window:
        assert (await call("POST", f"/sap/admin/windows/{win}/open", a)).status_code == 200
    if eligible:
        r = await call("POST", f"/sap/admin/windows/{win}/eligibility", a, json={"decisions": [{"student_id": str(uid), "state": "eligible"}]})
        assert r.status_code == 200 and r.json()["ok_count"] == 1, r.text
    if with_fee:
        r = await call("POST", "/sap/admin/fee-structures", a, json={
            "programme_id": str(W["prog"]), "calendar_id": str(cal), "term_id": W["terms"][target], "lines": [{"component_id": W["component"], "amount": fee}]})
        assert r.status_code == 201, r.text
        assert (await call("POST", f"/sap/admin/fee-structures/{r.json()['id']}/activate", a)).status_code == 200
    return {"key": key, "uid": uid, "cal": cal, "batch": batch, "window": win, "token": await student_token(key), "admin": a, "sems": sems, "win_sem": win_sem}


async def add_student(sc, key: str, *, eligible: bool = True) -> dict:
    """Another student in the same batch/window as scenario `sc`."""
    uid = await mk_user(key, UserRole.STUDENT, program_id=W["prog"], college_id=W["college"])
    r = await call("POST", "/sap/admin/students/assignments/confirm", sc["admin"], json={
        "items": [{"student_id": str(uid)}], "batch_id": sc["batch"], "structure_id": W["structure"], "term_id": W["terms"][0]})
    assert r.status_code == 200 and r.json()["ok_count"] == 1, r.text
    if eligible:
        r = await call("POST", f"/sap/admin/windows/{sc['window']}/eligibility", sc["admin"], json={"decisions": [{"student_id": str(uid), "state": "eligible"}]})
        assert r.json()["ok_count"] == 1, r.text
    return {**sc, "key": key, "uid": uid, "token": await student_token(key)}


async def apply(sc) -> str:
    r = await call("POST", "/sap/student/admissions", sc["token"], json={"window_id": sc["window"]})
    assert r.status_code == 201, r.text
    sc["admission"] = r.json()["id"]
    return sc["admission"]


async def case_id(sc) -> str:
    return await scalar("select id::text from ams_sap_clearance_cases where admission_id = :a", a=sc["admission"])


async def upload_clearance(sc, label="clr"):
    return await call("POST", f"/sap/student/admissions/{sc['admission']}/clearance", sc["token"], files=pdf_file(label), data={"note": "filled"})


async def approve_clearance(sc, remark=None):
    return await call("POST", f"/sap/admin/clearance/{await case_id(sc)}/approve", sc["admin"], json={"remark": remark})


async def to_payable(sc) -> dict:
    """apply -> upload clearance -> approve (issues the obligation). Returns the student's admission view."""
    await apply(sc)
    assert (await upload_clearance(sc)).status_code == 201
    r = await approve_clearance(sc)
    assert r.status_code == 200, r.text
    v = (await call("GET", f"/sap/student/admissions/{sc['admission']}", sc["token"])).json()
    sc["obligation"] = v["obligation"]["id"]
    return v


def idem() -> dict:
    return {"Idempotency-Key": uuid.uuid4().hex}


async def start_online(sc, key=None):
    return await call("POST", f"/sap/student/obligations/{sc['obligation']}/payments/online", sc["token"], headers={"Idempotency-Key": key or uuid.uuid4().hex})


async def start_offline(sc, key=None):
    return await call("POST", f"/sap/student/obligations/{sc['obligation']}/payments/offline", sc["token"], headers={"Idempotency-Key": key or uuid.uuid4().hex})


def simulator():
    from app.core.sap.gateways import get_gateway
    return get_gateway("simulator")


async def deliver(ref: str, *, status=None, amount=None, bad_signature=False) -> httpx.Response:
    """POST a (signed) simulator callback to the PUBLIC callback route, exactly as the gateway would."""
    body, headers = simulator().build_callback(ref, bad_signature=bad_signature, status=status, amount=amount)
    return await call("POST", "/sap/payments/callback/simulator", None, content=body, headers=headers)


async def pay_status(sc, payment_id: str) -> str:
    return await scalar("select status from ams_sap_payments where id = :p", p=payment_id)


async def verify_connection() -> None:
    """Re-check the LIVE connection: loopback server, dedicated test database, development/test marker."""
    async with AsyncSessionLocal() as db:
        name, addr, marker = (await db.execute(text("select current_database(), host(inet_server_addr()), (select value from ams_sap_environment)"))).one()
    assert name == TEST_DB and name.startswith(TEST_DB_PREFIX), f"connected to {name!r}, not the dedicated test database"
    assert addr in ("127.0.0.1", "::1", None), f"connected to server {addr!r}"
    assert marker in ("development", "test"), f"the test database is marked {marker!r}"


async def teardown() -> None:
    """Removes every synthetic row in FK-respecting order. The append-only triggers allow DELETE only inside a transaction that set
    `sap.allow_purge` (their own maintenance setting); nothing here disables foreign keys or triggers."""
    async with AsyncSessionLocal() as db:
        await db.execute(text("select set_config('sap.allow_purge', 'on', true)"))
        u = [r[0] for r in (await db.execute(text("select id from ams_users where email like :p"), {"p": f"{PFX}%"})).all()]
        p = [r[0] for r in (await db.execute(text("select id from ams_programs where code like 'ZZT%'"))).all()]
        col = [r[0] for r in (await db.execute(text("select id from ams_colleges where code like 'ZZTC%'"))).all()]
        cal = [r[0] for r in (await db.execute(text("select id from ams_academic_calendars where name like 'ZZTEST SP2%'"))).all()]
        files = [str(r[0]) for r in (await db.execute(text("select id from ams_sap_files where owner_student_id = ANY(:u) or uploaded_by = ANY(:u)"), {"u": u})).all()]
        pays = "select id from ams_sap_payments where student_id = ANY(:u)"
        steps = [
            f"delete from ams_sap_reconciliation_findings where payment_id in ({pays})",
            "delete from ams_sap_reconciliation_runs",
            "delete from ams_sap_worker_heartbeat where worker like 'zztest%' or last_run_at >= :t0 or started_at >= :t0",
            f"delete from ams_sap_gateway_attempts where payment_id in ({pays}) or (payment_id is null and attempted_at >= :t0)",
            "delete from ams_sap_repeat_placements where student_id = ANY(:u)",
            "delete from ams_sap_standing_checks where student_id = ANY(:u)",
            "delete from ams_student_semester_result_versions where student_id = ANY(:u)",
            "delete from ams_student_semester_result_courses where result_id in (select id from ams_student_semester_results where student_id = ANY(:u))",
            "delete from ams_student_semester_results where student_id = ANY(:u)",
            "delete from ams_sap_admission_reopenings where admission_id in (select id from ams_sap_semester_admissions where student_id = ANY(:u))",
            f"delete from ams_sap_payment_confirmations where payment_id in ({pays})",
            f"delete from ams_sap_payment_evidence_reviews where evidence_id in (select id from ams_sap_payment_evidence where payment_id in ({pays}))",
            f"delete from ams_sap_payment_evidence where payment_id in ({pays})",
            f"delete from ams_sap_gateway_verifications where payment_id in ({pays})",
            f"delete from ams_sap_payment_status_history where payment_id in ({pays})",
            f"delete from ams_sap_finance_requests where payment_id in ({pays}) or admission_id in (select id from ams_sap_semester_admissions where student_id = ANY(:u))",
            f"delete from ams_sap_refund_history where refund_id in (select id from ams_sap_refunds where payment_id in ({pays}))",
            f"delete from ams_sap_refund_decisions where payment_id in ({pays})",
            f"delete from ams_sap_refunds where payment_id in ({pays})",
            f"delete from ams_sap_payment_events where payment_id in ({pays}) or (payment_id is null and received_at >= :t0)",
            "delete from ams_sap_payments where student_id = ANY(:u)",
            "delete from ams_sap_fee_obligation_lines where obligation_id in (select id from ams_sap_fee_obligations where student_id = ANY(:u))",
            "delete from ams_sap_fee_obligations where student_id = ANY(:u)",
            "delete from ams_sap_clearance_reviews where submission_id in (select s.id from ams_sap_clearance_submissions s join ams_sap_clearance_cases c on c.id = s.case_id join ams_sap_semester_admissions a on a.id = c.admission_id where a.student_id = ANY(:u))",
            "delete from ams_sap_clearance_submissions where case_id in (select c.id from ams_sap_clearance_cases c join ams_sap_semester_admissions a on a.id = c.admission_id where a.student_id = ANY(:u))",
            "delete from ams_sap_clearance_cases where admission_id in (select id from ams_sap_semester_admissions where student_id = ANY(:u))",
            "update ams_sap_student_progression set admission_id = null where student_id = ANY(:u) and admission_id is not null",   # purge exemption: breaks the FK cycle
            "delete from ams_sap_semester_admissions where student_id = ANY(:u)",
            "delete from ams_sap_admission_eligibility where student_id = ANY(:u) or window_id in (select id from ams_sap_admission_windows where programme_id = ANY(:p))",
            "delete from ams_sap_clearance_form_templates where published_by = ANY(:u)",
            "delete from ams_sap_files where owner_student_id = ANY(:u) or uploaded_by = ANY(:u)",
            "delete from ams_sap_student_progression where student_id = ANY(:u)",
            "delete from ams_sap_admission_windows where programme_id = ANY(:p)",
            "delete from ams_sap_fee_structure_lines where structure_id in (select id from ams_sap_fee_structures where programme_id = ANY(:p))",
            "delete from ams_sap_fee_structures where programme_id = ANY(:p)",
            "delete from ams_sap_fee_components where created_by = ANY(:u) or code like 'ZZT%'",
            "delete from ams_sap_batch_corrections where student_id = ANY(:u) or requested_by = ANY(:u)",
            "delete from ams_sap_student_profiles where student_id = ANY(:u)",
            "delete from ams_sap_batches where programme_id = ANY(:p)",
            "delete from ams_sap_programme_terms where structure_id in (select id from ams_sap_programme_structures where programme_id = ANY(:p))",
            "delete from ams_sap_programme_structures where programme_id = ANY(:p)",
            # UG workflow rows (tests/test_ug_workflow.py): results, outcomes, assignments, gradesheets (entries, marks, cycles, stages, components) of the test students / calendars
            "delete from ams_ug_year_result_courses where result_id in (select id from ams_ug_year_results where student_id = ANY(:u))",
            "delete from ams_ug_year_results where student_id = ANY(:u)",
            "delete from ams_ug_year_assignments where student_id = ANY(:u)",
            # UG expansion rows: final results, internship, repeat overrides, moderation committees (of the test calendars) and their members / proposals
            "delete from ams_orientation_candidates where created_by = ANY(:u) or college_id = ANY(:col)",
            "delete from ams_ug_final_results where student_id = ANY(:u)",
            "delete from ams_ug_internship_record_versions where record_id in (select id from ams_ug_internship_records where student_id = ANY(:u))",
            "delete from ams_ug_internship_records where student_id = ANY(:u)",
            "delete from ams_ug_internship_batches where calendar_id = ANY(:cal) or program_id = ANY(:p)",
            "delete from ams_ug_repeat_overrides where student_id = ANY(:u)",
            "delete from ams_ug_moderation_committees where calendar_id = ANY(:cal) or program_id = ANY(:p)",     # cascades: members, proposals
            "delete from ams_grade_sheets where offering_id in (select id from ams_course_offerings where calendar_id = ANY(:cal))",   # cascades: components, entries (+marks, outcomes), cycles, stages
            "delete from ams_notifications where user_id = ANY(:u)",
            "delete from ams_audit_logs where action like 'ug.%' and created_at >= :t0",
            # AMS objects the integration tests create (dummy courses / offerings / registrations of the test students and calendars)
            "delete from ams_withdrawal_requests where enrollment_id in (select id from ams_student_enrollments where student_id = ANY(:u))",
            "delete from ams_student_enrollments where student_id = ANY(:u) or offering_id in (select id from ams_course_offerings where calendar_id = ANY(:cal))",
            "delete from ams_course_registrations where student_id = ANY(:u) or calendar_id = ANY(:cal)",
            "delete from ams_offering_faculty where offering_id in (select id from ams_course_offerings where calendar_id = ANY(:cal))",
            "delete from ams_course_offerings where calendar_id = ANY(:cal)",
            "delete from ams_courses where title like 'ZZTEST%'",
            "delete from ams_committee_members where committee_id in (select id from ams_advisory_committees where student_id = ANY(:u))",
            "delete from ams_advisory_committees where student_id = ANY(:u)",
            "delete from ams_audit_logs where user_id = ANY(:u) or (action like 'sap.%' and created_at >= :t0)",
            "delete from ams_email_outbox where recipient like :pfx",
            "delete from ams_refresh_tokens where user_id = ANY(:u)",
            "delete from ams_user_role_assignments where user_id = ANY(:u)",
            "delete from ams_users where id = ANY(:u)",
            "delete from ams_departments where name like 'ZZTEST UG%'",
            "delete from ams_college_programs where program_id = ANY(:p)",
            "delete from ams_programs where id = ANY(:p)",
            "delete from ams_colleges where id = ANY(:col)",
            "delete from ams_academic_calendars where id = ANY(:cal)",
        ]
        for st in steps:
            await db.execute(text(st), {"u": u, "p": p, "col": col, "cal": cal, "t0": T0, "pfx": f"{PFX}%"})
        await db.commit()
    for f in files:
        shutil.rmtree(Path(settings.UPLOAD_DIR) / "sap" / f, ignore_errors=True)
    try:
        simulator().reset()
    except Exception:  # noqa: BLE001
        pass


async def residue() -> dict:
    async with AsyncSessionLocal() as db:
        q = {
            "users": "select count(*) from ams_users where email like 'zztest_sp2_%'",
            "programmes": "select count(*) from ams_programs where code like 'ZZT%'",
            "calendars": "select count(*) from ams_academic_calendars where name like 'ZZTEST SP2%'",
            "colleges": "select count(*) from ams_colleges where code like 'ZZTC%'",
            "sap_rows": "select 0",
        }
        out = {k: (await db.execute(text(v))).scalar_one() for k, v in q.items()}
        out["sap_rows"] = sum([(await db.execute(text(f"select count(*) from {t}"))).scalar_one()
                               for (t,) in (await db.execute(text("select tablename from pg_tables where tablename like 'ams_sap_%' and tablename <> 'ams_sap_environment'"))).all()])
        return out


async def main(title: str, tests: list, *, world: bool = True, level: str = "UG") -> int:
    print(f"{title} — tag {TAG} — disposable database {TEST_DB}")
    await verify_connection()
    try:
        if world:
            await setup_world(level)
        for name, fn in tests:
            await run(name, fn)
    finally:
        await teardown()
        print("residue after teardown:", await residue())
        await engine.dispose()
        await drop_test_database()
        print("disposable database dropped:", TEST_DB)
    print(f"\n{len(RESULTS.passed)} passed, {len(RESULTS.failed)} failed")
    for n, d in RESULTS.failed:
        print(f"  FAILED: {n} — {d}")
    return 1 if RESULTS.failed else 0


def entry(title: str, tests: list, *, world: bool = True, level: str = "UG"):
    sys.exit(asyncio.run(main(title, tests, world=world, level=level)))
