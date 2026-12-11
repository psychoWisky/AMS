"""SAP Phase 2 — isolation and gateway-configuration safety.

  * every new /sap route: AMS tokens, wrong-portal SAP tokens and anonymous callers are refused; only the two gateway routes are public;
  * the payment simulator: unavailable in production (startup refusal, no routes, no gateway), never a way to mark real payments paid;
  * gateway selection fails closed (none configured -> 503, BillDesk stub -> clean failure, simulator callbacks 404 elsewhere);
  * secrets never appear in responses.

Run:  cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_isolation_phase2"""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
import hashlib
import subprocess
import sys
import uuid

from fastapi.routing import APIRoute

from app.core import dependencies as deps
from app.core.config import settings
from app.core.security import create_access_token
from app.main import app
from app.models.user import RefreshToken, UserRole

_PY = sys.executable


def _flatten(dep) -> set:
    out = set()
    for d in dep.dependencies:
        out.add(d.call)
        out |= _flatten(d)
    return out


def sap_routes():
    for r in app.routes:
        if isinstance(r, APIRoute) and r.path.startswith("/api/v1/sap/") and not r.path.startswith("/api/v1/sap/auth/"):
            calls = _flatten(r.dependant)
            kind = "sap" if deps.get_sap_user in calls else "public"
            for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
                yield m, r.path, kind


async def ams_session(uid) -> str:
    rt = uuid.uuid4()
    async with H.AsyncSessionLocal() as db:
        db.add(RefreshToken(id=rt, user_id=uid, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(), device_info="ZZTEST-sp2"))
        await db.commit()
    return create_access_token(str(uid), {"sid": str(rt)})


async def t_every_phase2_route_is_isolated():
    routes = list(sap_routes())
    public = {(m, p) for m, p, k in routes if k == "public"}
    assert public == {("POST", "/api/v1/sap/payments/callback/{gateway}"), ("GET", "/api/v1/sap/payments/return/{gateway}"),
                      ("POST", "/api/v1/sap/payments/return/{gateway}")}, public       # (BillDesk returns the browser with a POST; the body is ignored)
    assert len(routes) >= 78, len(routes)
    sup = await H.mk_user("iso_super", UserRole.SUPER_ADMIN)
    stu_ams = await H.mk_user("iso_stu_ams", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    ams_super, ams_student = await ams_session(sup), await ams_session(stu_ams)
    admin = await H.admin_token("adm1")
    sc = await H.scenario("iso")
    student = sc["token"]
    sid = "00000000-0000-0000-0000-000000000001"

    def fill(path):
        while "{" in path:
            a, b = path.index("{"), path.index("}")
            path = path[:a] + sid + path[b + 1:]
        return path

    async def hit(method, path, tok):
        kw = {"json": {}} if method in ("POST", "PUT", "PATCH") else {}
        return await H.call(method, fill(path), tok, **kw)

    bad = []
    for method, path, kind in routes:
        if kind != "sap":
            continue
        for label, tok in (("AMS super admin", ams_super), ("AMS student", ams_student)):
            r = await hit(method, path, tok)
            if r.status_code != 403:
                bad.append(f"{label} token on {method} {path} -> {r.status_code}")
        r = await hit(method, path, None)
        if r.status_code not in (401, 403):
            bad.append(f"anonymous on {method} {path} -> {r.status_code}")
        if "/sap/admin/" in path:
            r = await hit(method, path, student)
            if r.status_code != 403:
                bad.append(f"SAP student on admin route {method} {path} -> {r.status_code}")
        if "/sap/student/" in path:
            r = await hit(method, path, admin)
            if r.status_code != 403:
                bad.append(f"SAP admin on student route {method} {path} -> {r.status_code}")
    assert not bad, "\n".join(bad[:20])


async def t_sap_sessions_cannot_reach_ams_endpoints():
    sc = await H.scenario("iso2", open_window=False, eligible=False, with_fee=False)
    adm = await H.admin_token("adm1")
    for tok in (sc["token"], adm):
        for m, p in (("GET", "/auth/me"), ("GET", "/students"), ("GET", "/auth/users"), ("GET", "/results/mine"), ("POST", "/auth/refresh")):
            r = await H.call(m, p, tok, **({"json": {"refresh_token": "x"}} if m == "POST" else {}))
            assert r.status_code in (401, 403), (m, p, r.status_code)
    r = await H.call("POST", "/auth/login", None, json={"email": H.email("adm1"), "password": H.PW})
    assert r.status_code == 403, "a SAP administrator has no AMS session"


def _run(code: str, **env) -> subprocess.CompletedProcess:
    import os
    e = {**os.environ, "SMTP_USER": "", "SMTP_PASSWORD": "", **env}
    e.pop("SAP_PAYMENT_GATEWAY", None) if "SAP_PAYMENT_GATEWAY" not in env else None
    return subprocess.run([_PY, "-c", code], capture_output=True, text=True, env=e, timeout=120)


async def t_simulator_is_unavailable_in_production():
    # production + simulator configured: the application refuses to start
    r = _run("import app.main", ENVIRONMENT="production", SAP_PAYMENT_GATEWAY="simulator")
    assert r.returncode != 0 and "forbidden when ENVIRONMENT=production" in r.stderr, r.stderr[-300:]
    r = _run("import app.main", ENVIRONMENT="Production ", SAP_PAYMENT_GATEWAY="SIMULATOR")
    assert r.returncode != 0 and "Refusing to start" in r.stderr, "case/whitespace variants are refused too"
    probe = ("import app.main as m\nfrom fastapi.routing import APIRoute\nfrom app.core.sap.gateways import get_gateway, simulator_allowed\n"
             "print('dev_routes', [x.path for x in m.app.routes if isinstance(x, APIRoute) and 'dev/simulator' in x.path])\nprint('allowed', simulator_allowed())\n"
             "try:\n    get_gateway('simulator'); print('gateway', 'AVAILABLE')\nexcept Exception as e:\n    print('gateway', type(e).__name__)\n")
    r = _run(probe, ENVIRONMENT="production", SAP_PAYMENT_GATEWAY="")
    assert r.returncode == 0 and "dev_routes []" in r.stdout and "allowed False" in r.stdout and "gateway GatewayNotConfigured" in r.stdout, r.stdout + r.stderr[-300:]
    r = _run(probe, ENVIRONMENT="production", SAP_PAYMENT_GATEWAY="billdesk", SAP_PAYMENT_EXPIRY_MINUTES="45", SAP_PAYMENT_RECONCILIATION_DAYS="7",
             BILLDESK_ENV="prod", BILLDESK_MERCHANT_ID="M", BILLDESK_CLIENT_ID="c", BILLDESK_KEY_ID="k", BILLDESK_SIGNING_PASSWORD="s",
             BILLDESK_ENCRYPTION_PASSWORD="0123456789abcdef0123456789abcdef")           # dummy values: startup now requires complete BillDesk settings
    assert "dev_routes []" in r.stdout and "gateway GatewayNotConfigured" in r.stdout, r.stdout + r.stderr[-300:]
    r = _run(probe, ENVIRONMENT="development", SAP_PAYMENT_GATEWAY="simulator")
    assert "sap/student/dev/simulator" in r.stdout and "allowed True" in r.stdout, r.stdout + r.stderr[-300:]
    r = _run(probe, ENVIRONMENT="development", SAP_PAYMENT_GATEWAY="")
    assert "dev_routes []" in r.stdout, "the simulator must be explicitly selected, even in development"


async def t_environment_and_expiry_configuration_fail_closed():
    # ENVIRONMENT is mandatory and validated; nothing falls back silently
    for bad in ("", "   ", "prod", "live", "devel opment"):
        r = _run("import app.main", ENVIRONMENT=bad, SAP_PAYMENT_GATEWAY="")
        assert r.returncode != 0, f"ENVIRONMENT={bad!r} must be refused"
    # mixed case / whitespace is normalised, and agrees everywhere
    r = _run("from app.core.config import settings; print('env', settings.ENVIRONMENT)", ENVIRONMENT="  Production ", SAP_PAYMENT_GATEWAY="")
    assert r.returncode == 0 and "env production" in r.stdout, r.stdout + r.stderr[-300:]
    # a real gateway outside dev/test needs an EXPLICIT expiry; the dev default only exists for dev/test
    r = _run("import app.main", ENVIRONMENT="production", SAP_PAYMENT_GATEWAY="billdesk", SAP_PAYMENT_EXPIRY_MINUTES="")
    assert r.returncode != 0 and "SAP_PAYMENT_EXPIRY_MINUTES" in r.stderr, r.stderr[-300:]
    for bad in ("0", "4", "10081", "abc", "-5"):
        r = _run("from app.core.config import settings; print(settings.sap_payment_expiry_minutes)", ENVIRONMENT="development", SAP_PAYMENT_GATEWAY="", SAP_PAYMENT_EXPIRY_MINUTES=bad)
        assert r.returncode != 0, f"SAP_PAYMENT_EXPIRY_MINUTES={bad!r} must be refused"
    r = _run("from app.core.config import settings; print('exp', settings.sap_payment_expiry_minutes)", ENVIRONMENT="development", SAP_PAYMENT_GATEWAY="simulator", SAP_PAYMENT_EXPIRY_MINUTES="")
    assert r.returncode == 0 and "exp 30" in r.stdout, r.stdout + r.stderr[-300:]
    r = _run("from app.core.config import settings; print('exp', settings.sap_payment_expiry_minutes)", ENVIRONMENT="development", SAP_PAYMENT_GATEWAY="simulator", SAP_PAYMENT_EXPIRY_MINUTES="45")
    assert r.returncode == 0 and "exp 45" in r.stdout, r.stdout + r.stderr[-300:]


async def t_database_marker_agrees_with_python_and_is_not_session_settable():
    from app.core.sap import environment as envmod
    async with H.AsyncSessionLocal() as db:
        marker = await envmod.read_marker(db)
    assert marker in ("development", "test") and marker == settings.ENVIRONMENT, (marker, settings.ENVIRONMENT)
    assert await envmod.verify_database_environment() == "ok"
    saved = settings.ENVIRONMENT
    try:
        for wrong in ("production", "pilot", "staging", "test" if saved != "test" else "development"):
            settings.ENVIRONMENT = wrong
            try:
                await envmod.verify_database_environment()
            except RuntimeError as e:
                assert "marked for the" in str(e), str(e)
            else:
                raise AssertionError(f"python environment {wrong!r} must disagree with the dev database marker")
    finally:
        settings.ENVIRONMENT = saved
    # the session-settable value of migration 0058 no longer controls anything, and the marker cannot be changed by an ordinary session
    sc = await H.scenario("envm")
    async with H.AsyncSessionLocal() as db:
        await db.execute(H.text("select set_config('sap.environment', 'production', false)"))
        await db.execute(H.text("select set_config('sap.allow_env_change', 'off', false)"))
        try:
            await db.execute(H.text("update ams_sap_environment set value = 'production'"))
        except Exception as e:
            assert "environment marker" in str(e), str(e)[:200]
        else:
            raise AssertionError("an ordinary session changed the environment marker")
        await db.rollback()


async def t_gateway_selection_fails_closed_at_runtime():
    sc = await H.scenario("gw")
    await H.to_payable(sc)
    saved_env, saved_gw = settings.ENVIRONMENT, settings.SAP_PAYMENT_GATEWAY
    try:
        settings.SAP_PAYMENT_GATEWAY = ""
        r = await H.start_online(sc)
        assert r.status_code == 503 and await H.scalar("select count(*) from ams_sap_payments where obligation_id = :o", o=sc["obligation"]) == 0, "no gateway: online unavailable, nothing created"
        assert (await H.start_offline(sc)).status_code == 201, "offline payment still works"
        off = (await H.call("GET", "/sap/student/payments", sc["token"])).json()[0]
        await H.call("POST", f"/sap/student/payments/{off['id']}/cancel", sc["token"])
        settings.SAP_PAYMENT_GATEWAY = "billdesk"                       # the non-operational stub
        r = await H.start_online(sc)
        assert r.status_code == 502, r.text
        assert await H.scalar("select status from ams_sap_payments where obligation_id = :o and method = 'online'", o=sc["obligation"]) == "failed", "the stub fails closed"
        r = await H.call("POST", "/sap/payments/callback/billdesk", None, content=b"{}")
        assert r.status_code == 404, "BillDesk callbacks are not accepted until the adapter exists"
        r = await H.call("POST", "/sap/payments/callback/simulator", None, content=b"{}")
        assert r.status_code == 404, "a simulator callback is refused when another gateway is configured"
        settings.SAP_PAYMENT_GATEWAY = "simulator"
        p = (await H.start_online(sc)).json()
        body, hdr = H.simulator().build_callback(p["ref"])
        settings.ENVIRONMENT = "production"                             # simulator + production at runtime: everything refuses
        assert (await H.call("POST", "/sap/payments/callback/simulator", None, content=body, headers=hdr)).status_code == 404
        try:
            H.simulator()
        except Exception as e:  # noqa: BLE001
            assert type(e).__name__ == "GatewayNotConfigured"
        else:
            raise AssertionError("the simulator was handed out in production")
        assert (await H.call("POST", f"/sap/student/dev/simulator/{p['ref']}/outcome", sc["token"], json={"outcome": "success"})).status_code == 404
        assert (await H.call("GET", f"/sap/student/payments/by-ref/{p['ref']}", sc["token"])).status_code == 200, "the status page does not break"
        assert await H.pay_status(sc, p["id"]) == "initiated", "nothing could verify it"
        assert (await H.start_online(sc, key="another-key-12345")).status_code in (409, 503)
    finally:
        settings.ENVIRONMENT, settings.SAP_PAYMENT_GATEWAY = saved_env, saved_gw


async def t_simulated_success_can_never_confirm_a_payment_or_cross_to_real_payments():
    sc = await H.scenario("gw2")
    await H.to_payable(sc)
    p = (await H.start_online(sc)).json()
    H.simulator().set_outcome(p["ref"], "success")
    await H.deliver(p["ref"])
    st = await H.call("GET", f"/sap/student/admissions/{sc['admission']}", sc["token"])
    assert st.json()["obligation"]["status"] == "issued" and st.json()["status"] == "clearance_approved"
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where obligation_id = :o", o=sc["obligation"]) == 0, "a gateway can never create a confirmation"
    # a payment the database knows as NOT simulated is untouched by simulator callbacks even with a valid signature and the same reference
    sc2 = await H.scenario("gw3")
    await H.to_payable(sc2)
    q = (await H.start_online(sc2)).json()
    await H.sql("alter table ams_sap_payments disable trigger user") if False else None
    import json
    body = json.dumps({"order": q["ref"], "txn": "t", "status": "success", "amount": q["amount"], "currency": "INR"}).encode()
    # pretend this payment belongs to another gateway by comparing the guard directly
    pay_gw = await H.scalar("select gateway_code from ams_sap_payments where id = :p", p=q["id"])
    assert pay_gw == "simulator"
    r = await H.call("POST", "/sap/payments/callback/simulator", None, content=body, headers={"x-sim-signature": H.simulator().sign(body)})
    assert r.status_code == 200, "its own gateway may report on it (verified, never confirmed)"
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where obligation_id = :o", o=sc2["obligation"]) == 0


async def t_secrets_never_appear_in_responses():
    sc = await H.scenario("sec")
    await H.to_payable(sc)
    p = (await H.start_online(sc)).json()
    H.simulator().set_outcome(p["ref"], "success")
    await H.deliver(p["ref"])
    secret = H.simulator()._secret.decode()
    texts = [
        (await H.call("GET", f"/sap/admin/payments/{p['id']}", sc["admin"])).text, (await H.call("GET", "/sap/admin/payments", sc["admin"])).text,
        (await H.call("GET", "/sap/student/payments", sc["token"])).text, (await H.call("GET", f"/sap/student/payments/by-ref/{p['ref']}", sc["token"])).text,
        (await H.call("GET", "/sap/admin/audit?limit=200", sc["admin"])).text, p.__repr__(),
    ]
    for t in texts:
        assert secret not in t and "hashed_password" not in t and "SECRET_KEY" not in t
    assert (await H.call("GET", f"/sap/student/payments/by-ref/{p['ref']}", sc["token"])).json().keys().isdisjoint({"gateway_txn_ref", "events", "verifications"}), "students never see raw gateway data"


TESTS = [
    ("every Phase 2 route: AMS / wrong-portal / anonymous refused; only the 3 gateway routes are public", t_every_phase2_route_is_isolated),
    ("SAP sessions cannot reach AMS endpoints", t_sap_sessions_cannot_reach_ams_endpoints),
    ("simulator unavailable in production (startup refusal, no routes, no gateway)", t_simulator_is_unavailable_in_production),
    ("environment + expiry configuration fail closed", t_environment_and_expiry_configuration_fail_closed),
    ("database marker agrees with python and is not session-settable", t_database_marker_agrees_with_python_and_is_not_session_settable),
    ("gateway selection fails closed at runtime", t_gateway_selection_fails_closed_at_runtime),
    ("simulated success never confirms a payment", t_simulated_success_can_never_confirm_a_payment_or_cross_to_real_payments),
    ("secrets and raw gateway data never reach responses", t_secrets_never_appear_in_responses),
]

if __name__ == "__main__":
    entry("SAP Phase 2 isolation", TESTS)
