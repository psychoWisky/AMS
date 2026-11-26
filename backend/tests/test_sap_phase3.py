"""SAP Phase 3 - gateway error handling, payment reconciliation, double-payment manual review, rejected-admission reopening, worker reliability.

Every database test runs on a DISPOSABLE loopback database (tests/sap_harness.py). Gateway failures are injected into the simulator instance
(no network, no BillDesk assumptions). Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_phase3"""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
from tests import sap_adapter_conformance as conformance
import asyncio
import uuid
from datetime import timedelta
from decimal import Decimal

from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core import sap_expiry_worker as worker
from app.core.config import SIMULATOR_ENVIRONMENTS, Settings, settings
from app.core.sap import environment, expiry, heartbeat, reconciliation
from app.core.sap.gateways import client as gateway_client
from app.core.sap.gateways.base import GatewayProtocolError, GatewayRejected, GatewayServiceError, GatewayStatus


# ── helpers ─────────────────────────────────────────────────────────────────────────────────────────────────────────────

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


async def payable(key, **kw) -> dict:
    sc = await H.scenario(key, **kw)
    await H.to_payable(sc)
    return sc


async def online(sc) -> dict:
    r = await H.start_online(sc)
    assert r.status_code == 201, r.text
    sc["pay"] = r.json()
    return r.json()


async def backdate(pid, minutes=5):
    await H.sql("update ams_sap_payments set expires_at = now() - make_interval(mins => :m) where id = :p", m=minutes, p=pid)


async def status(pid):
    return await H.scalar("select status from ams_sap_payments where id = :p", p=pid)


async def reason(pid):
    return await H.scalar("select review_reason from ams_sap_payments where id = :p", p=pid)


async def history(pid):
    return [r[0] for r in (await H.sql("select to_status from ams_sap_payment_status_history where payment_id = :p order by seq", p=pid)).all()]


async def attempts(pid, outcome=None):
    q = "select outcome, tries, kind, error_class from ams_sap_gateway_attempts where payment_id = :p" + (" and outcome = :o" if outcome else "") + " order by attempted_at"
    return (await H.sql(q, p=pid, o=outcome)).all()


async def sweep(limit=50):
    async with H.AsyncSessionLocal() as db:
        return await expiry.sweep(db, limit)


async def recon(**kw):
    return await reconciliation.run_reconciliation("admin", recheck_after=timedelta(0), **kw)


async def open_findings(pid):
    return sorted(r[0] for r in (await H.sql("select kind from ams_sap_reconciliation_findings where payment_id = :p and resolved_at is null", p=pid)).all())


async def verify_online(sc) -> dict:
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success")
    r = await H.deliver(p["ref"])
    assert r.status_code == 200 and r.json()["outcome"] == "verified", r.text
    return p


async def confirm(sc, pid):
    return await H.call("POST", f"/sap/admin/payments/{pid}/confirm", sc["admin"], json={})


async def resolve(sc, pid, decision, remark="a reviewed remark"):
    return await H.call("POST", f"/sap/admin/payments/{pid}/resolve-review", sc["admin"], json={"decision": decision, "remark": remark})


async def no_credit(sc, *pids):
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = ANY(:p)", p=list(pids)) == 0
    assert await H.scalar("select status from ams_sap_fee_obligations where id = :o", o=sc["obligation"]) == "issued"


class Fault:
    """Temporarily make the simulator's status query (optionally only for some orders) or checkout misbehave."""

    def __init__(self, behaviour, refs=None, checkout=None):
        self.behaviour, self.refs, self.checkout = behaviour, refs, checkout

    def __enter__(self):
        sim = H.simulator()
        orig_q, orig_c = sim.query_status, sim.create_checkout
        fault = self

        async def q(ref):
            if fault.behaviour is not None and (fault.refs is None or ref in fault.refs):
                return await fault.behaviour(ref)
            return await orig_q(ref)

        async def c(request):
            if fault.checkout is not None:
                return await fault.checkout(request)
            return await orig_c(request)

        sim.query_status, sim.create_checkout = q, c
        return self

    def __exit__(self, *a):
        sim = H.simulator()
        sim.__dict__.pop("query_status", None)
        sim.__dict__.pop("create_checkout", None)


def raising(exc_factory):
    async def b(ref):
        raise exc_factory()
    return b


async def hang(ref):
    await asyncio.sleep(30)


class Cfg:
    """Temporarily override settings (restored on exit)."""

    def __init__(self, **kw):
        self.kw, self.old = kw, {}

    def __enter__(self):
        for k, v in self.kw.items():
            self.old[k] = getattr(settings, k)
            object.__setattr__(settings, k, v)

    def __exit__(self, *a):
        for k, v in self.old.items():
            object.__setattr__(settings, k, v)


# ══ A. gateway error handling ═══════════════════════════════════════════════════════════════════════════════════════════

async def t_timeout_connection_and_service_errors_are_classified_retried_and_logged():
    sc = await payable("g1")
    p = await online(sc)
    pid = p["id"]
    with Cfg(SAP_GATEWAY_TIMEOUT_SECONDS=1, SAP_GATEWAY_MAX_ATTEMPTS=2):
        with Fault(hang):
            r = await H.call("POST", f"/sap/admin/payments/{pid}/reverify", sc["admin"])
        assert r.status_code == 503, r.text
        a = await attempts(pid, "timeout")
        assert len(a) == 1 and a[0][1] == 2 and a[0][2] == "status_query", a            # transient: tried twice, one logged outcome
        with Fault(raising(lambda: ConnectionRefusedError("secret-host.example:443 refused"))):
            assert (await H.call("POST", f"/sap/admin/payments/{pid}/reverify", sc["admin"])).status_code == 503
        assert [x[1] for x in await attempts(pid, "connection")] == [2]
        with Fault(raising(lambda: GatewayServiceError("503 from gateway"))):
            assert (await H.call("POST", f"/sap/admin/payments/{pid}/reverify", sc["admin"])).status_code == 503
        assert [x[1] for x in await attempts(pid, "service_error")] == [2]
        with Fault(raising(lambda: GatewayRejected("bad credentials"))):
            assert (await H.call("POST", f"/sap/admin/payments/{pid}/reverify", sc["admin"])).status_code == 503
        assert [x[1] for x in await attempts(pid, "rejected")] == [1], "a non-transient error is not retried"
    assert await status(pid) == "initiated", "an outage changes nothing"
    assert await H.scalar("select count(*) from ams_sap_gateway_verifications where payment_id = :p", p=pid) == 0
    # no message / secret is ever stored: the log has no free-text column and the error class is the exception's CLASS name
    for row in await attempts(pid):
        assert "secret-host" not in " ".join(str(x) for x in row)
    # a healthy answer afterwards works and is logged as ok
    r = await H.call("POST", f"/sap/admin/payments/{pid}/reverify", sc["admin"])
    assert r.status_code == 200, r.text
    assert (await attempts(pid, "ok"))


async def t_malformed_and_unknown_gateway_responses():
    sc = await payable("g2")
    p = await online(sc)
    pid, ref = p["id"], p["ref"]

    async def not_a_status(r):
        return {"status": "success"}

    async def wrong_order(r):
        return GatewayStatus("SOMEONE-ELSE", "success", amount=Decimal("1.00"), currency="INR")

    async def bad_amount(r):
        return GatewayStatus(r, "success", amount=Decimal("NaN"), currency="INR")

    async def bad_currency(r):
        return GatewayStatus(r, "success", amount=Decimal("1.00"), currency="RUPEES")

    async def odd_status(r):
        return GatewayStatus(r, "WEIRD_NEW_STATE", raw_status="WEIRD_NEW_STATE", amount=Decimal("1.00"), currency="INR")

    for fn in (not_a_status, wrong_order, bad_amount, bad_currency):
        with Fault(fn):
            assert (await H.call("POST", f"/sap/admin/payments/{pid}/reverify", sc["admin"])).status_code == 503
    assert len(await attempts(pid, "malformed_response")) == 4
    assert await status(pid) == "initiated" and await H.scalar("select count(*) from ams_sap_gateway_verifications where payment_id = :p", p=pid) == 0
    with Fault(odd_status):                                        # an unmapped status is 'unknown': nothing changes, and it is on record
        r = await H.call("POST", f"/sap/admin/payments/{pid}/reverify", sc["admin"])
        assert r.status_code == 200 and r.json()["outcome"] == "unknown", r.text
    assert len(await attempts(pid, "unknown_status")) == 1 and await status(pid) == "initiated"
    # an unknown status on an EXPIRED attempt still expires it (releases the slot) - the status was unusable, not a success
    await backdate(pid)
    with Fault(odd_status):
        assert await sweep() == {"expired": 1}
    assert await status(pid) == "expired"
    await no_credit(sc, pid)


async def t_checkout_failure_is_never_retried():
    sc = await payable("g3")

    async def boom(request):
        raise asyncio.TimeoutError()
    with Cfg(SAP_GATEWAY_TIMEOUT_SECONDS=1, SAP_GATEWAY_MAX_ATTEMPTS=3):
        with Fault(None, checkout=boom):
            r = await H.start_online(sc)
    assert r.status_code == 502, r.text
    pid = await H.scalar("select id::text from ams_sap_payments where obligation_id = :o", o=sc["obligation"])
    a = await attempts(pid)
    assert len(a) == 1 and a[0][0] == "timeout" and a[0][1] == 1 and a[0][2] == "checkout", a   # exactly one attempt, no retry
    assert await status(pid) == "failed"
    r = await H.start_online(sc)                                   # the student can simply start again
    assert r.status_code == 201, r.text


async def t_callback_then_status_query_failure_keeps_the_event_and_retries_cleanly():
    sc = await payable("g4")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success")
    body, headers = H.simulator().build_callback(p["ref"])

    async def post():
        return await H.call("POST", "/sap/payments/callback/simulator", None, content=body, headers=headers)
    with Fault(raising(lambda: ConnectionError("down"))):
        r = await post()
    assert r.status_code == 503, r.text
    ev = (await H.sql("select outcome, signature_state from ams_sap_payment_events where payment_id = :p", p=p["id"])).all()
    assert ev == [(None, "valid")], ev                              # the authenticated callback is kept, UNPROCESSED
    assert await status(p["id"]) == "initiated"
    r = await post()                                                # the gateway retries the very same body
    assert r.status_code == 200 and r.json()["outcome"] == "verified", r.text
    assert await H.scalar("select outcome from ams_sap_payment_events where payment_id = :p", p=p["id"]) == "verified"
    assert (await post()).json()["outcome"] == "duplicate"
    assert await H.scalar("select count(*) from ams_sap_payment_events where payment_id = :p", p=p["id"]) == 1
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0, "a callback never confirms"


async def t_amount_currency_and_transaction_reference_mismatches_go_to_review():
    # amount
    sc = await payable("m1")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success", amount=Decimal("1.00"))
    assert (await H.deliver(p["ref"])).json()["outcome"] == "mismatch"
    assert await status(p["id"]) == "needs_review" and await reason(p["id"]) == "amount_mismatch"
    # currency
    sc = await payable("m2")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success", currency="USD")
    assert (await H.deliver(p["ref"])).json()["outcome"] == "mismatch"
    assert await status(p["id"]) == "needs_review" and await reason(p["id"]) == "currency_mismatch"
    # transaction reference differs from the one already recorded for this payment
    sc = await payable("m3")
    p = await online(sc)
    await H.sql("update ams_sap_payments set gateway_txn_ref = 'SIMTXN-RECORDED' where id = :p", p=p["id"])
    H.simulator().set_outcome(p["ref"], "success")
    assert (await H.deliver(p["ref"])).json()["outcome"] == "mismatch"
    assert await status(p["id"]) == "needs_review" and await reason(p["id"]) == "transaction_reference_mismatch"
    assert await H.scalar("select outcome from ams_sap_gateway_verifications where payment_id = :p", p=p["id"]) == "mismatch"
    # transaction reference already owned by ANOTHER payment of the gateway
    sc = await payable("m4")
    p = await online(sc)
    owner = await H.scalar("select gateway_txn_ref from ams_sap_payments where id = (select id from ams_sap_payments where gateway_txn_ref = 'SIMTXN-RECORDED' limit 1)")
    H.simulator()._orders[p["ref"]]["txn"] = owner
    H.simulator().set_outcome(p["ref"], "success")
    assert (await H.deliver(p["ref"])).json()["outcome"] == "mismatch"
    assert await reason(p["id"]) == "transaction_reference_conflict"
    # a VERIFIED payment whose gateway data later changes is a contradiction, never silently accepted
    sc = await payable("m5")
    p = await verify_online(sc)
    assert await status(p["id"]) == "gateway_verified"
    H.simulator()._orders[p["ref"]]["txn"] = "SIMTXN-DIFFERENT"
    assert (await H.deliver(p["ref"])).json()["outcome"] == "contradiction"
    assert await status(p["id"]) == "needs_review" and await reason(p["id"]) == "gateway_contradiction"
    # nothing above was credited
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations") == 0


async def t_adapter_conformance_suite_for_the_simulator_and_the_billdesk_stub():
    sc = await payable("g5")
    p = await online(sc)
    done = await conformance.check_adapter_contract(H.simulator(), p["ref"])
    assert "known order: validated status" in done and "callback authentication fails closed" in done, done
    from app.core.sap.gateways.billdesk import BillDeskGateway
    done = await conformance.check_adapter_contract(BillDeskGateway(), operational=False)
    assert "non-operational adapter fails closed" in done, done


async def t_gateway_error_classification_unit():
    assert isinstance(gateway_client.classify(asyncio.TimeoutError()), type(gateway_client.classify(TimeoutError())))
    assert gateway_client.classify(ConnectionResetError()).kind == "connection"
    assert gateway_client.classify(RuntimeError("anything")).kind == "malformed_response"
    assert GatewayServiceError().transient and not GatewayRejected().transient and not GatewayProtocolError().transient


# ══ B. reconciliation and sweep reliability ═════════════════════════════════════════════════════════════════════════════

async def t_missed_callback_on_an_expired_payment_becomes_a_review_case_never_a_credit():
    sc = await payable("r1")
    p = await online(sc)
    await backdate(p["id"])
    assert await sweep() == {"expired": 1}
    H.simulator().set_outcome(p["ref"], "success")                 # the callback never arrives
    res = await recon()
    assert res["status"] == "completed" and res["counts"]["polled"] >= 1, res
    assert await status(p["id"]) == "needs_review" and await reason(p["id"]) == "late_success_after_close"
    assert {"manual_review", "late_success"} <= set(await open_findings(p["id"]))
    await no_credit(sc, p["id"])
    assert await H.scalar("select count(*) from ams_sap_gateway_verifications where payment_id = :p and outcome = 'accepted'", p=p["id"]) == 1, "evidence preserved"
    assert (await history(p["id"]))[-2:] == ["expired", "needs_review"]


async def t_reconciliation_lookback_is_configurable_and_validated():
    sc = await payable("r2")
    p = await online(sc)
    await backdate(p["id"])
    await sweep()
    await H.sql("update ams_sap_payments set created_at = now() - interval '10 days' where id = :p", p=p["id"])
    H.simulator().set_outcome(p["ref"], "success")
    with Cfg(SAP_PAYMENT_RECONCILIATION_DAYS=7):
        res = await recon()
        assert res["counts"]["lookback_days"] == 7
    assert await status(p["id"]) == "expired", "outside a 7-day window it is not re-checked"
    with Cfg(SAP_PAYMENT_RECONCILIATION_DAYS=30):
        res = await recon()
        assert res["counts"]["lookback_days"] == 30
    assert await status(p["id"]) == "needs_review", "inside a 30-day window the late success is found"
    base = settings.model_dump()
    for bad in (0, -1, 366, "abc", 1.5 * 1000):
        try:
            Settings.model_validate({**base, "SAP_PAYMENT_RECONCILIATION_DAYS": bad})
        except Exception:  # noqa: BLE001
            continue
        raise AssertionError(f"accepted unsafe reconciliation period {bad!r}")
    assert Settings.model_validate({**base, "SAP_PAYMENT_RECONCILIATION_DAYS": "14"}).SAP_PAYMENT_RECONCILIATION_DAYS == 14


async def t_reconciliation_does_not_guess_a_period_outside_development():
    assert settings.ENVIRONMENT in SIMULATOR_ENVIRONMENTS and settings.sap_reconciliation_days == 7, "development: documented operational default"
    prod = Settings.model_validate({**settings.model_dump(), "ENVIRONMENT": "production", "SAP_PAYMENT_RECONCILIATION_DAYS": None})
    assert prod.sap_reconciliation_days is None, "no silent production default"
    with Cfg(ENVIRONMENT="production", SAP_PAYMENT_RECONCILIATION_DAYS=None):
        try:
            await reconciliation.run_reconciliation("admin")
        except reconciliation.ReconciliationNotConfigured:
            pass
        else:
            raise AssertionError("reconciliation ran without a configured period")
        r = await H.call("POST", "/sap/admin/reconciliation/run", await H.admin_token("adm1"))
        assert r.status_code == 503, r.text
    with Cfg(ENVIRONMENT="production", SAP_PAYMENT_GATEWAY="billdesk", SAP_PAYMENT_EXPIRY_MINUTES=30, SAP_PAYMENT_RECONCILIATION_DAYS=None):
        from app.core.sap.gateways import assert_safe_gateway_configuration
        try:
            assert_safe_gateway_configuration()
        except RuntimeError as e:
            assert "SAP_PAYMENT_RECONCILIATION_DAYS" in str(e)
        else:
            raise AssertionError("startup accepted a production gateway without a reconciliation period")


async def t_gateway_outage_in_a_batch_and_a_poisoned_payment_do_not_starve_the_rest():
    scs = [await payable(f"s{i}") for i in range(6)]
    ps = [await online(sc) for sc in scs]
    for i, p in enumerate(ps):
        await H.sql("update ams_sap_payments set expires_at = now() - make_interval(mins => :m) where id = :p", m=60 - i, p=p["id"])   # ps[0] is the OLDEST
    poison = {ps[0]["ref"]}
    with Fault(raising(lambda: RuntimeError("poisoned")), refs=poison):
        c1 = await sweep(limit=3)
        assert c1.get("gateway_error") == 1 and c1.get("expired") == 2, c1
        c2 = await sweep(limit=3)                                   # the failing payment moved to the back: the next three are served
        assert c2.get("expired") == 3, c2
    states = [await status(p["id"]) for p in ps]
    assert states == ["initiated"] + ["expired"] * 5, states
    assert await attempts(ps[0]["id"], "malformed_response"), "the adapter's unexpected exception is classified and logged"
    # an exception that escapes even the per-payment handling is counted and the batch goes on
    orig = expiry.resolve_expired

    async def flaky(db, pid):
        if str(pid) == ps[0]["id"]:
            raise RuntimeError("unexpected")
        return await orig(db, pid)
    expiry.resolve_expired = flaky
    try:
        c3 = await sweep(limit=3)
    finally:
        expiry.resolve_expired = orig
    assert c3.get("error") == 1, c3
    # once the gateway answers, the previously poisoned payment is processed normally
    assert await sweep() == {"expired": 1} and await status(ps[0]["id"]) == "expired"


async def t_a_gateway_outage_stops_the_batch_early_and_changes_nothing():
    scs = [await payable(f"o{i}") for i in range(6)]
    ps = [await online(sc) for sc in scs]
    for p in ps:
        await backdate(p["id"])
    with Fault(raising(lambda: ConnectionError("gateway down"))):
        c = await sweep(limit=10)
    assert c.get("gateway_error") == expiry.OUTAGE_ABORT_AFTER and c.get("aborted_gateway_outage") == 6 - expiry.OUTAGE_ABORT_AFTER, c
    assert [await status(p["id"]) for p in ps] == ["initiated"] * 6, "a gateway outage never expires or fails a payment"
    c = await sweep(limit=10)
    assert c == {"expired": 6}, c


async def t_reconciliation_is_idempotent_and_findings_follow_the_facts():
    sc = await payable("r3")
    p = await online(sc)
    await backdate(p["id"])
    await sweep()
    H.simulator().set_outcome(p["ref"], "success")
    r1 = await recon()
    n1 = await H.scalar("select count(*) from ams_sap_reconciliation_findings where payment_id = :p", p=p["id"])
    r2 = await recon()
    r3 = await recon()
    assert await H.scalar("select count(*) from ams_sap_reconciliation_findings where payment_id = :p", p=p["id"]) == n1 == 2, "no duplicate findings"
    assert r2["counts"]["new"] == 0 and r3["counts"]["new"] == 0 and r2["counts"]["open"] >= 2
    assert await H.scalar("select count(*) from ams_sap_payment_status_history where payment_id = :p and to_status = 'needs_review'", p=p["id"]) == 1, "no repeated state change"
    await no_credit(sc, p["id"])
    # the administrator resolves it -> the findings resolve themselves on the next run
    assert (await resolve(sc, p["id"], "cancel")).status_code == 200
    r4 = await recon()
    assert r4["counts"]["resolved"] >= 2 and await open_findings(p["id"]) == []
    assert await status(p["id"]) == "cancelled", "an administrator-adjudicated payment is not pulled back into review by the next pass"
    assert (await recon())["counts"]["new"] == 0
    runs = await H.scalar("select count(*) from ams_sap_reconciliation_runs where status = 'completed'")
    assert runs >= 4
    assert await H.scalar("select count(*) from ams_audit_logs where action = 'sap.reconciliation.run'") >= 4, "every pass is audited"


async def t_reconciliation_tells_a_gateway_outage_from_a_failed_payment():
    sc = await payable("r4")
    p = await online(sc)
    await backdate(p["id"])
    await sweep()
    await H.sql("update ams_sap_payments set last_verify_attempt_at = now() where id <> :p", p=p["id"])     # this payment is the one asked about first
    await H.sql("update ams_sap_payments set last_verify_attempt_at = null where id = :p", p=p["id"])
    with Fault(raising(lambda: ConnectionError("down"))):
        res = await recon()
    assert res["status"] == "completed" and res["gateway_health"] in ("unavailable", "degraded") and res["counts"]["gateway_errors"] >= 1, res
    assert await status(p["id"]) == "expired", "an outage is not a failed payment"
    assert "verification_error" in await open_findings(p["id"])
    last = (await H.call("GET", "/sap/admin/payments-overview", sc["admin"])).json()
    assert last["reconciliation"]["last_run"]["gateway_health"] in ("unavailable", "degraded") and last["gateway_trouble_24h"].get("connection", 0) >= 1
    res = await recon()                                              # the gateway is back: the finding resolves
    assert res["gateway_health"] == "ok" and "verification_error" not in await open_findings(p["id"])


async def t_concurrent_reconciliation_passes_are_safe():
    sc = await payable("r5")
    p = await online(sc)
    await backdate(p["id"])
    await sweep()
    H.simulator().set_outcome(p["ref"], "success")
    rs = await asyncio.gather(*[recon() for _ in range(4)])
    assert all(r["status"] in ("completed", "already_running") for r in rs) and any(r["status"] == "completed" for r in rs), rs
    assert await H.scalar("select count(*) from ams_sap_reconciliation_runs where status = 'running'") == 0
    assert await open_findings(p["id"]) == ["late_success", "manual_review"]
    assert await H.scalar("select count(*) from ams_sap_payment_status_history where payment_id = :p and to_status = 'needs_review'", p=p["id"]) == 1
    # a crashed pass is abandoned and does not block the next one
    await H.sql("insert into ams_sap_reconciliation_runs (status, source, lookback_days, started_at) values ('running', 'worker', 7, now() - interval '3 hours')")
    res = await recon()
    assert res["status"] == "completed"
    assert await H.scalar("select count(*) from ams_sap_reconciliation_runs where status = 'abandoned'") >= 1


async def t_unprocessed_callbacks_verified_unconfirmed_and_unadmitted_are_reported():
    sc = await payable("r6")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success")
    body, headers = H.simulator().build_callback(p["ref"])
    with Fault(raising(lambda: ConnectionError("down"))):
        assert (await H.call("POST", "/sap/payments/callback/simulator", None, content=body, headers=headers)).status_code == 503
    reconciliation.UNPROCESSED_CALLBACK_AFTER = timedelta(0)        # (events are immutable, so the test shortens the grace period instead of ageing the row)
    await recon()
    assert "unprocessed_callback" in await open_findings(p["id"])
    assert (await H.call("POST", "/sap/payments/callback/simulator", None, content=body, headers=headers)).json()["outcome"] == "verified"
    await recon()
    f = await open_findings(p["id"])
    assert "verified_unconfirmed" in f and "unprocessed_callback" not in f, f
    assert (await confirm(sc, p["id"])).status_code == 200
    await recon()
    f = await open_findings(p["id"])
    assert f == ["confirmed_not_admitted"], f                      # confirmed, admission awaiting the administrator's FINAL confirmation
    r = await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/confirm", sc["admin"])
    assert r.status_code == 200, r.text
    await recon()
    assert await open_findings(p["id"]) == []


# ══ C. double payment ═══════════════════════════════════════════════════════════════════════════════════════════════════

async def _second_payment_after_confirmation(key):
    """A expires, B is paid and CONFIRMED, then A's money arrives."""
    sc = await payable(key)
    a = await online(sc)
    await backdate(a["id"])
    await sweep()
    b = await verify_online(sc)
    assert (await confirm(sc, b["id"])).status_code == 200
    H.simulator().set_outcome(a["ref"], "success")
    r = await H.deliver(a["ref"])
    assert r.status_code == 200 and r.json()["outcome"] == "duplicate_payment", r.text
    return sc, a, b


async def t_a_second_payment_for_a_paid_obligation_stays_in_manual_review():
    sc, a, b = await _second_payment_after_confirmation("d1")
    assert await status(a["id"]) == "needs_review" and await reason(a["id"]) == "duplicate_payment"
    assert await status(b["id"]) == "confirmed"
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where obligation_id = :o", o=sc["obligation"]) == 1
    assert await H.scalar("select status from ams_sap_fee_obligations where id = :o", o=sc["obligation"]) == "paid"
    assert await H.scalar("select count(*) from ams_sap_gateway_verifications where payment_id = :p and outcome = 'accepted'", p=a["id"]) == 1, "gateway evidence preserved"
    assert (await history(a["id"]))[-1] == "needs_review"
    # it can never be confirmed, reinstated, failed or cancelled; every attempt is a clean 409
    assert (await confirm(sc, a["id"])).status_code == 409
    for dec in ("reinstate", "fail", "cancel"):
        r = await resolve(sc, a["id"], dec)
        assert r.status_code == 409 and "already paid" in r.text, (dec, r.text)
    assert await status(a["id"]) == "needs_review"
    # remarks are mandatory for every administrative decision
    for rem in (None, "", "   "):
        r = await H.call("POST", f"/sap/admin/payments/{a['id']}/resolve-review", sc["admin"], json={"decision": "note", "remark": rem})
        assert r.status_code == 422, (rem, r.text)
    r = await resolve(sc, a["id"], "note", "Student contacted; awaiting AVFU refund policy.")
    assert r.status_code == 200 and r.json()["status"] == "needs_review"
    # the admin sees the original and the later payment together, with the reason and the note
    d = (await H.call("GET", f"/sap/admin/payments/{a['id']}", sc["admin"])).json()
    assert d["review_reason"] == "duplicate_payment" and d["is_duplicate"] is True
    assert {x["id"]: x["status"] for x in d["related_payments"]} == {a["id"]: "needs_review", b["id"]: "confirmed"}
    assert [n["remark"] for n in d["review_notes"]] == ["Student contacted; awaiting AVFU refund policy."]
    assert any(v["outcome"] == "accepted" for v in d["verifications"])
    assert await H.scalar("select count(*) from ams_audit_logs where entity_id = :p and action = 'sap.payment.review_note'", p=a["id"]) == 1
    # the student is told not to pay again and is not told it succeeded
    v = [x for x in (await H.call("GET", "/sap/student/payments", sc["token"])).json() if x["id"] == a["id"]][0]
    assert v["under_review"] is True and "NOT make any further payment" in v["message"] and "succe" not in v["message"].lower()
    # a student cannot start another payment for a paid fee
    assert (await H.start_online(sc)).status_code == 409
    # the review does not trap the admission: it can still be finalised
    r = await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/confirm", sc["admin"])
    assert r.status_code == 200, r.text
    # reconciliation reports the duplicate, and never touches it
    await recon()
    assert {"duplicate_payment", "manual_review"} <= set(await open_findings(a["id"]))
    assert await status(a["id"]) == "needs_review"


async def t_a_held_late_success_becomes_a_duplicate_when_the_other_payment_is_confirmed():
    sc = await payable("d2")
    a = await online(sc)
    await backdate(a["id"])
    await sweep()
    b = await verify_online(sc)                                     # B is verified but NOT yet confirmed
    H.simulator().set_outcome(a["ref"], "success")
    assert (await H.deliver(a["ref"])).json()["outcome"] == "late_success_review"
    assert await reason(a["id"]) == "late_success_after_close"
    assert (await confirm(sc, b["id"])).status_code == 200          # B confirmed -> A is now money for an already-paid fee
    assert await reason(a["id"]) == "obligation_already_paid" and await status(a["id"]) == "needs_review"
    r = await resolve(sc, a["id"], "reinstate")
    assert r.status_code == 409, r.text
    r = await resolve(sc, a["id"], "fail")
    assert r.status_code == 409, r.text
    # a pre-Phase-3 row (no reason recorded) is still recognised as a duplicate because its obligation is paid
    await H.sql("update ams_sap_payments set review_reason = null where id = :p", p=a["id"])
    assert (await resolve(sc, a["id"], "cancel")).status_code == 409
    d = (await H.call("GET", f"/sap/admin/payments/{a['id']}", sc["admin"])).json()
    assert d["is_duplicate"] is True


async def t_the_database_refuses_a_second_confirmation_even_for_a_direct_write():
    sc, a, b = await _second_payment_after_confirmation("d3")
    vid = await H.scalar("select id::text from ams_sap_gateway_verifications where payment_id = :p and outcome = 'accepted'", p=a["id"])
    await H.sql("update ams_sap_payments set status = 'gateway_verified' where id = :p", p=a["id"])       # the transition table permits review -> verified
    await db_error("""insert into ams_sap_payment_confirmations (payment_id, obligation_id, confirmed_by, basis, verification_id)
                      values (:p, :o, :u, 'gateway_verification', :v)""", "uq_sap_confirmation_one_per_obligation", p=a["id"], o=sc["obligation"], u=sc["uid"], v=vid)
    # and the service refuses it too (the obligation is no longer payable)
    r = await confirm(sc, a["id"])
    assert r.status_code == 409, r.text
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where obligation_id = :o", o=sc["obligation"]) == 1


# ══ D. reopening a rejected admission ═══════════════════════════════════════════════════════════════════════════════════

async def reject(sc, remark="not eligible this term"):
    r = await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reject", sc["admin"], json={"remark": remark})
    assert r.status_code == 200, r.text


async def reopen(sc, remark="Reviewed: rejection was an error", token=None):
    return await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reopen", token or sc["admin"], json={"remark": remark})


async def counts(sc) -> dict:
    a = sc["admission"]
    q = {
        "admissions": ("select count(*) from ams_sap_semester_admissions where student_id = :u", {"u": sc["uid"]}),
        "obligations": ("select count(*) from ams_sap_fee_obligations where admission_id = :a", {"a": a}),
        "payments": ("select count(*) from ams_sap_payments where obligation_id in (select id from ams_sap_fee_obligations where admission_id = :a)", {"a": a}),
        "cases": ("select count(*) from ams_sap_clearance_cases where admission_id = :a", {"a": a}),
        "submissions": ("select count(*) from ams_sap_clearance_submissions where case_id in (select id from ams_sap_clearance_cases where admission_id = :a)", {"a": a}),
        "progressions": ("select count(*) from ams_sap_student_progression where student_id = :u", {"u": sc["uid"]}),
    }
    return {k: await H.scalar(s, **p) for k, (s, p) in q.items()}


async def t_a_rejected_admission_can_be_reopened_by_a_sap_admin_with_history_preserved():
    sc = await payable("ro1")
    before = await counts(sc)
    await reject(sc)
    assert (await H.call("GET", f"/sap/admin/admissions/{sc['admission']}", sc["admin"])).json()["status"] == "rejected"
    r = await reopen(sc)
    assert r.status_code == 200 and r.json()["status"] == "clearance_approved" and r.json()["reopen_count"] == 1, r.text
    assert await counts(sc) == before, "nothing was created or deleted: same admission, obligation, clearance, no payment, no progression"
    row = (await H.sql("select seq, remark, previous_status, new_status, rejection_remark, rejected_by is not null from ams_sap_admission_reopenings where admission_id = :a", a=sc["admission"])).one()
    assert row == (1, "Reviewed: rejection was an error", "rejected", "clearance_approved", "not eligible this term", True), row
    acts = [x[0] for x in (await H.sql("select action from ams_audit_logs where entity_id = :a and action like 'sap.admission.%' order by created_at", a=sc["admission"])).all()]
    assert "sap.admission.reject" in acts and acts[-1] == "sap.admission.reopen", acts     # the original rejection event is preserved
    d = (await H.call("GET", f"/sap/admin/admissions/{sc['admission']}", sc["admin"])).json()
    assert d["status"] == "clearance_approved" and d["reopenings"][0]["rejection_remark"] == "not eligible this term"
    # the student may pay against the SAME obligation, and still cannot apply a second time
    p = await online(sc)
    assert await H.scalar("select obligation_id::text from ams_sap_payments where id = :p", p=p["id"]) == sc["obligation"]
    assert (await H.call("POST", "/sap/student/admissions", sc["token"], json={"window_id": sc["window"]})).status_code == 409
    after = await counts(sc)
    assert after["obligations"] == 1 and after["admissions"] == 1 and after["payments"] == 1


async def t_reopening_preserves_a_confirmed_payment_and_the_admission_can_then_be_finalised():
    sc = await payable("ro2")
    p = await verify_online(sc)
    assert (await confirm(sc, p["id"])).status_code == 200
    # a confirmed payment: the admission is rejected (not cancelled), the payment and paid obligation stay
    await reject(sc)
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p["id"]) == "confirmed"
    r = await reopen(sc)
    assert r.status_code == 200 and r.json()["status"] == "awaiting_confirmation", r.text
    assert await H.scalar("select status from ams_sap_fee_obligations where id = :o", o=sc["obligation"]) == "paid"
    assert await H.scalar("select count(*) from ams_sap_payments where obligation_id = :o", o=sc["obligation"]) == 1
    r = await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/confirm", sc["admin"])
    assert r.status_code == 200 and r.json()["status"] == "completed", r.text
    assert await H.scalar("select count(*) from ams_sap_student_progression where admission_id = :a", a=sc["admission"]) == 1
    assert (await reopen(sc)).status_code == 409, "a completed admission is final"


async def t_reopening_requires_a_sap_admin_a_remark_and_a_rejected_admission():
    sc = await payable("ro3")
    assert (await reopen(sc)).status_code == 409, "an admission that is not rejected cannot be reopened"
    await reject(sc)
    assert (await reopen(sc, token=sc["token"])).status_code in (401, 403), "a student cannot reopen"
    assert (await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reopen", None, json={"remark": "x"})).status_code in (401, 403)
    for rem in (None, "", "   "):
        r = await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reopen", sc["admin"], json={"remark": rem})
        assert r.status_code == 422, (rem, r.text)
    assert await H.scalar("select status from ams_sap_semester_admissions where id = :a", a=sc["admission"]) == "rejected"
    assert await H.scalar("select count(*) from ams_sap_admission_reopenings where admission_id = :a", a=sc["admission"]) == 0
    assert (await H.call("POST", f"/sap/admin/admissions/{uuid.uuid4()}/reopen", sc["admin"], json={"remark": "x"})).status_code == 404
    # cancelled stays terminal
    sc2 = await payable("ro3b")
    r = await H.call("POST", f"/sap/admin/admissions/{sc2['admission']}/cancel", sc2["admin"], json={"remark": "withdrawn"})
    assert r.status_code == 200, r.text
    assert (await reopen(sc2)).status_code == 409


async def t_reopening_does_not_bypass_a_closed_window_or_failed_revalidation():
    sc = await payable("ro4")
    await reject(sc)
    r = await H.call("POST", f"/sap/admin/windows/{sc['window']}/close", sc["admin"])
    assert r.status_code == 200, r.text
    r = await reopen(sc)
    assert r.status_code == 409 and "window" in r.text.lower(), r.text
    assert await H.scalar("select status from ams_sap_semester_admissions where id = :a", a=sc["admission"]) == "rejected"
    r = await H.call("POST", f"/sap/admin/windows/{sc['window']}/open", sc["admin"])
    assert r.status_code == 200, r.text
    # eligibility withdrawn
    await H.sql("update ams_sap_admission_eligibility set state = 'ineligible' where window_id = :w and student_id = :u", w=sc["window"], u=sc["uid"])
    r = await reopen(sc)
    assert r.status_code == 409 and "eligible" in r.text.lower(), r.text
    await H.sql("update ams_sap_admission_eligibility set state = 'eligible' where window_id = :w and student_id = :u", w=sc["window"], u=sc["uid"])
    # inactive student / changed programme
    await H.sql("update ams_users set is_active = false where id = :u", u=sc["uid"])
    r = await reopen(sc)
    assert r.status_code == 409 and "no longer active" in r.text, r.text
    await H.sql("update ams_users set is_active = true where id = :u", u=sc["uid"])
    other = await H.scalar("select id::text from ams_programs where code like 'ZZT%' and id <> (select program_id from ams_users where id = :u) limit 1", u=sc["uid"])
    if other:
        await H.sql("update ams_users set program_id = :p where id = :u", p=other, u=sc["uid"])
        r = await reopen(sc)
        assert r.status_code == 409 and "programme" in r.text.lower(), r.text
        await H.sql("update ams_users set program_id = (select programme_id from ams_sap_student_profiles where student_id = :u) where id = :u", u=sc["uid"])
    assert (await reopen(sc)).status_code == 200, "once every condition holds again, it can be reopened"
    assert await H.scalar("select count(*) from ams_sap_admission_reopenings where admission_id = :a", a=sc["admission"]) == 1


async def t_concurrent_reopening_has_exactly_one_winner_and_a_second_rejection_can_be_reopened_again():
    sc = await payable("ro5")
    await reject(sc)
    rs = await asyncio.gather(*[reopen(sc, f"concurrent {i}") for i in range(6)])
    codes = sorted(r.status_code for r in rs)
    assert codes == [200] + [409] * 5, codes
    assert await H.scalar("select count(*) from ams_sap_admission_reopenings where admission_id = :a", a=sc["admission"]) == 1
    assert await H.scalar("select reopen_count from ams_sap_semester_admissions where id = :a", a=sc["admission"]) == 1
    await reject(sc, "rejected again")
    r = await reopen(sc, "second reopening")
    assert r.status_code == 200 and r.json()["reopen_count"] == 2
    assert [x[0] for x in (await H.sql("select seq from ams_sap_admission_reopenings where admission_id = :a order by seq", a=sc["admission"])).all()] == [1, 2]
    assert (await H.sql("select rejection_remark from ams_sap_admission_reopenings where admission_id = :a and seq = 2", a=sc["admission"])).scalar_one() == "rejected again"
    assert (await counts(sc))["admissions"] == 1 and (await counts(sc))["obligations"] == 1


# ══ E. worker ═══════════════════════════════════════════════════════════════════════════════════════════════════════════

async def t_invalid_worker_configuration_is_rejected():
    base = settings.model_dump()
    bad = [("SAP_EXPIRY_WORKER_POLL_INTERVAL", v) for v in (0, -5, 4, 3601)] + [("SAP_EXPIRY_WORKER_BATCH_SIZE", v) for v in (0, -1, 201, 10**6)] \
        + [("SAP_RECONCILIATION_INTERVAL_SECONDS", v) for v in (0, 59, 86401)] + [("SAP_RECONCILIATION_BATCH_SIZE", v) for v in (0, 501)] \
        + [("SAP_GATEWAY_TIMEOUT_SECONDS", v) for v in (0, 61)] + [("SAP_GATEWAY_MAX_ATTEMPTS", v) for v in (0, 6)]
    for k, v in bad:
        try:
            Settings.model_validate({**base, k: v})
        except Exception:  # noqa: BLE001
            continue
        raise AssertionError(f"accepted {k}={v}")
    ok = Settings.model_validate({**base, "SAP_EXPIRY_WORKER_POLL_INTERVAL": 60, "SAP_EXPIRY_WORKER_BATCH_SIZE": 20, "SAP_GATEWAY_MAX_ATTEMPTS": 1})
    assert ok.SAP_EXPIRY_WORKER_POLL_INTERVAL == 60


async def t_worker_refuses_to_start_on_an_environment_or_marker_mismatch():
    await worker.startup_checks()                                    # development database + development settings: fine
    with Cfg(ENVIRONMENT="staging", SAP_PAYMENT_GATEWAY=""):
        try:
            await worker.startup_checks()
        except RuntimeError as e:
            assert "marked for the 'development' environment" in str(e), e
        else:
            raise AssertionError("the worker started against a database marked for another environment")
    with Cfg(ENVIRONMENT="production", SAP_PAYMENT_GATEWAY="simulator"):
        try:
            await worker.startup_checks()
        except RuntimeError as e:
            assert "forbidden" in str(e)
        else:
            raise AssertionError("the worker accepted the simulator in production")
    orig = environment.read_marker

    async def absent(conn):
        return None
    environment.read_marker = absent
    try:
        assert await environment.verify_database_environment() == "absent"          # development/test: warned, tolerated
        try:
            await environment.verify_database_environment(require_marker=True)
        except RuntimeError as e:
            assert "no SAP environment marker" in str(e)
        else:
            raise AssertionError("a missing marker was tolerated outside development/test")
        with Cfg(ENVIRONMENT="production", SAP_PAYMENT_GATEWAY=""):
            try:
                await worker.startup_checks()
            except RuntimeError:
                pass
            else:
                raise AssertionError("the worker started in production without a database marker")
    finally:
        environment.read_marker = orig


async def t_worker_cycle_records_heartbeat_survives_failures_and_reports_staleness():
    await H.sql("delete from ams_sap_worker_heartbeat")
    assert (await heartbeat_status())["health"] == "never_run"
    await worker.run_cycle()
    s = await heartbeat_status()
    assert s["health"] == "running" and s["run_count"] == 1 and s["error_count"] == 0 and s["last_success_at"] and s["poll_interval_seconds"] == settings.SAP_EXPIRY_WORKER_POLL_INTERVAL
    orig = worker.run_once

    async def boom():
        raise RuntimeError("sweep exploded")
    worker.run_once = boom
    try:
        out = await worker.run_cycle()                              # must not raise
    finally:
        worker.run_once = orig
    s = await heartbeat_status()
    assert s["run_count"] == 2 and s["error_count"] == 1 and s["last_error"] == "RuntimeError" and s["last_error_at"], s
    assert "sweep exploded" not in str(s), "only the exception class is recorded"
    await H.sql("update ams_sap_worker_heartbeat set last_run_at = now() - interval '1 hour'")
    assert (await heartbeat_status())["health"] == "stale"
    ov = (await H.call("GET", "/sap/admin/payments-overview", await H.admin_token("adm1"))).json()
    assert ov["worker"]["health"] == "stale" and ov["reconciliation"]["configured"] is True


async def heartbeat_status():
    async with H.AsyncSessionLocal() as db:
        return await heartbeat.status(db)


async def t_restart_recovery_and_concurrent_workers_resolve_a_backlog_once():
    scs = [await payable(f"w{i}") for i in range(6)]
    ps = [await online(sc) for sc in scs]
    for p in ps:
        await backdate(p["id"])
    worker._last_reconciliation[0] = float("-inf")                            # a freshly started process
    rs = await asyncio.gather(*[worker.run_cycle() for _ in range(3)])          # three instances at once
    assert [await status(p["id"]) for p in ps] == ["expired"] * 6
    for p in ps:
        assert await H.scalar("select count(*) from ams_sap_payment_status_history where payment_id = :p and to_status = 'expired'", p=p["id"]) == 1
    assert all("expiry" in r for r in rs)
    s = await heartbeat_status()
    assert s["error_count"] == 1 or s["error_count"] == 0                                # (the earlier simulated failure may be counted)
    # "restart": a backlog created while no worker ran is resolved by the next process
    sc = await payable("w9")
    p = await online(sc)
    await backdate(p["id"])
    worker._last_reconciliation[0] = float("-inf")
    await worker.run_cycle()
    assert await status(p["id"]) == "expired"


async def t_graceful_shutdown_stops_the_loop():
    worker._shutdown.set()
    try:
        await asyncio.wait_for(worker.run_forever(), timeout=20)
    finally:
        worker._shutdown.clear()


# ══ F. targeted corrections: adjudicated payments, window lock, degraded heartbeat ═════════════════════════════════════════

async def _events(pid):
    return (await H.sql("select outcome from ams_sap_payment_events where payment_id = :p order by received_at", p=pid)).all()


async def _late_success_in_review(key, decision="cancel"):
    """A expires, its success is reported late (-> needs_review), then an administrator adjudicates it (cancelled / failed)."""
    sc = await payable(key)
    a = await online(sc)
    await backdate(a["id"])
    await sweep()
    H.simulator().set_outcome(a["ref"], "success")
    r = await H.deliver(a["ref"])
    assert r.json()["outcome"] == "late_success_review" and await status(a["id"]) == "needs_review", r.text
    assert (await resolve(sc, a["id"], decision, "reviewed and decided")).status_code == 200
    return sc, a


async def t_a_callback_after_adjudication_is_recorded_but_does_not_reopen_the_payment():
    for decision, final in (("cancel", "cancelled"), ("fail", "failed")):
        sc, a = await _late_success_in_review(f"ad{decision}", decision)
        assert await status(a["id"]) == final
        hist, ev0 = await history(a["id"]), await _events(a["id"])
        ver0 = await H.scalar("select count(*) from ams_sap_gateway_verifications where payment_id = :p", p=a["id"])
        reason0 = await reason(a["id"])
        # a DIFFERENT body (new timestamp) arrives for the adjudicated payment
        r2 = await H.deliver(a["ref"])
        assert r2.status_code == 200 and r2.json()["outcome"] == "ignored_adjudicated", r2.text
        assert await status(a["id"]) == final, "the administrator's decision stands"
        assert await history(a["id"]) == hist, "no state change, no new history row"
        assert await reason(a["id"]) == reason0
        ev1 = await _events(a["id"])
        assert len(ev1) == len(ev0) + 1 and ev1[-1][0] == "ignored_adjudicated", "the callback itself is recorded, with an explicit outcome"
        assert await H.scalar("select count(*) from ams_sap_gateway_verifications where payment_id = :p", p=a["id"]) == ver0 + 1, "the gateway evidence is kept"
        assert await H.scalar("select outcome from ams_sap_gateway_verifications where payment_id = :p order by verified_at desc limit 1", p=a["id"]) == "accepted"
        assert await H.scalar("select count(*) from ams_audit_logs where entity_id = :p and action = 'sap.payment.callback_after_adjudication'", p=a["id"]) == 1
        await no_credit(sc, a["id"])
        # exactly the SAME body again is an ordinary duplicate (idempotent): nothing new is stored
        body, headers = H.simulator().build_callback(a["ref"])
        post = lambda: H.call("POST", "/sap/payments/callback/simulator", None, content=body, headers=headers)  # noqa: E731
        assert (await post()).json()["outcome"] == "ignored_adjudicated"
        n = len(await _events(a["id"]))
        assert (await post()).json()["outcome"] == "duplicate" and len(await _events(a["id"])) == n
        assert await status(a["id"]) == final and await history(a["id"]) == hist
        # a failed report is still just stale, and authoritative verification is still used (the status comes from the gateway query)
        H.simulator().set_outcome(a["ref"], "failed")
        assert (await H.deliver(a["ref"])).json()["outcome"] == "ignored_stale"
        assert await status(a["id"]) == final


async def t_unadjudicated_late_success_still_enters_manual_review():
    # closed by an administrator WITHOUT going through review: a later success is still a review case
    sc = await payable("na1")
    a = await online(sc)
    r = await H.call("POST", f"/sap/admin/payments/{a['id']}/close", sc["admin"], json={"action": "cancel", "remark": "student asked"})
    assert r.status_code == 200 and await status(a["id"]) == "cancelled"
    H.simulator().set_outcome(a["ref"], "success")
    assert (await H.deliver(a["ref"])).json()["outcome"] == "late_success_review"
    assert await status(a["id"]) == "needs_review" and await reason(a["id"]) == "late_success_after_close"
    # failed at the gateway, then a late success
    sc = await payable("na2")
    b = await online(sc)
    H.simulator().set_outcome(b["ref"], "failed")
    assert (await H.deliver(b["ref"])).json()["outcome"] == "failed"
    H.simulator().set_outcome(b["ref"], "success")
    assert (await H.deliver(b["ref"])).json()["outcome"] == "late_success_review" and await status(b["id"]) == "needs_review"
    # while the payment is IN review, a further distinct callback changes nothing (and is not 'adjudicated')
    assert (await H.deliver(b["ref"])).json()["outcome"] == "already_in_review"
    assert (await history(b["id"])).count("needs_review") == 1
    await no_credit(sc, b["id"])
    # once an administrator reinstated it (not a failed/cancelled adjudication) it is a normal verified payment
    sc = await payable("na3")
    c = await online(sc)
    await backdate(c["id"])
    await sweep()
    H.simulator().set_outcome(c["ref"], "success")
    assert (await H.deliver(c["ref"])).json()["outcome"] == "late_success_review"
    assert (await resolve(sc, c["id"], "reinstate", "valid payment")).status_code == 200 and await status(c["id"]) == "gateway_verified"
    assert (await confirm(sc, c["id"])).status_code == 200


async def t_callbacks_racing_the_administrators_resolution_have_one_coherent_outcome():
    sc = await payable("ad3")
    a = await online(sc)
    await backdate(a["id"])
    await sweep()
    H.simulator().set_outcome(a["ref"], "success")
    assert (await H.deliver(a["ref"])).json()["outcome"] == "late_success_review"
    rs = await asyncio.gather(resolve(sc, a["id"], "cancel", "decided"), *[H.deliver(a["ref"]) for _ in range(6)])
    assert rs[0].status_code == 200, rs[0].text
    assert all(r.status_code == 200 and r.json()["outcome"] in ("already_in_review", "ignored_adjudicated") for r in rs[1:]), [r.text for r in rs[1:]]
    assert await status(a["id"]) == "cancelled"
    h = await history(a["id"])
    assert h.count("needs_review") == 1 and h.count("cancelled") == 1, h
    await no_credit(sc, a["id"])


async def t_reopening_takes_the_window_lock_and_is_serialised_with_closing_the_window():
    sc = await payable("rw0")
    await reject(sc)
    # deterministic: while a window close is IN FLIGHT (row locked), the reopening waits, then sees the closed window
    async with H.AsyncSessionLocal() as db:
        await db.execute(H.text("select 1 from ams_sap_admission_windows where id = :w for update"), {"w": sc["window"]})
        task = asyncio.create_task(reopen(sc))
        await asyncio.sleep(1.5)
        assert not task.done(), "reopen must wait for the window row lock"
        await db.execute(H.text("update ams_sap_admission_windows set status = 'closed', closed_at = now(), closed_by = :u where id = :w"), {"w": sc["window"], "u": sc["uid"]})
        await db.commit()
    r = await asyncio.wait_for(task, 30)
    assert r.status_code == 409 and "window" in r.text.lower(), r.text
    assert await H.scalar("select status from ams_sap_semester_admissions where id = :a", a=sc["admission"]) == "rejected"
    assert await H.scalar("select count(*) from ams_sap_admission_reopenings where admission_id = :a", a=sc["admission"]) == 0
    # concurrent: no deadlock, no 500, and every outcome is coherent whichever side wins
    pairs = []
    for i in range(1, 5):
        s2 = await payable(f"rw{i}")
        await reject(s2)
        pairs.append(s2)
    res = await asyncio.wait_for(asyncio.gather(*[x for s2 in pairs for x in (reopen(s2, f"concurrent {s2['key']}"), H.call("POST", f"/sap/admin/windows/{s2['window']}/close", s2["admin"]))]), 90)
    for k, s2 in enumerate(pairs):
        rr, cr = res[2 * k], res[2 * k + 1]
        assert cr.status_code == 200 and rr.status_code in (200, 409), (rr.text, cr.text)
        st = await H.scalar("select status from ams_sap_semester_admissions where id = :a", a=s2["admission"])
        if rr.status_code == 200:
            assert st != "rejected"
            assert await H.scalar("select reopened_at <= (select closed_at from ams_sap_admission_windows where id = :w) from ams_sap_admission_reopenings where admission_id = :a", w=s2["window"], a=s2["admission"]), \
                "a reopening may never commit after the window was closed"
        else:
            assert st == "rejected" and "window" in rr.text.lower()
        assert await H.scalar("select status from ams_sap_admission_windows where id = :w", w=s2["window"]) == "closed"


async def t_a_degraded_worker_cycle_is_reported_as_degraded_not_successful():
    await H.sql("delete from ams_sap_worker_heartbeat")
    worker._last_reconciliation[0] = float("inf")                   # keep reconciliation out of these cycles
    try:
        out = await worker.run_cycle()
        s1 = await heartbeat_status()
        assert out["status"] == "ok" and s1["health"] == "running" and s1["cycle_status"] == "ok" and s1["last_success_at"], s1
        ls1 = s1["last_success_at"]
        scs = [await payable(f"dg{i}") for i in range(3)]
        ps = [await online(sc) for sc in scs]
        for p in ps:
            await backdate(p["id"])
        with Fault(raising(lambda: ConnectionError("gateway down"))):
            out = await worker.run_cycle()
        s2 = await heartbeat_status()
        assert out["status"] == "degraded" and any("gateway_error" in r for r in out["degraded_reasons"]), out
        assert s2["health"] == "degraded" and s2["cycle_status"] == "degraded", s2
        assert s2["run_count"] == 2 and s2["error_count"] == 0, "a degraded cycle is a completed run, not an error"
        assert s2["last_success_at"] == ls1, "last_success_at only ever means a fully healthy cycle"
        assert s2["last_counts"]["degraded_reasons"] and s2["last_counts"]["expiry"].get("gateway_error") == 3
        assert [await status(p["id"]) for p in ps] == ["initiated"] * 3, "an outage changes no payment"
        ov = (await H.call("GET", "/sap/admin/payments-overview", await H.admin_token("adm1"))).json()
        assert ov["worker"]["health"] == "degraded" and ov["worker"]["cycle_status"] == "degraded"
        out = await worker.run_cycle()                              # the gateway is back
        s3 = await heartbeat_status()
        assert out["status"] == "ok" and s3["health"] == "running" and s3["last_success_at"] > ls1, s3
        assert [await status(p["id"]) for p in ps] == ["expired"] * 3
    finally:
        worker._last_reconciliation[0] = float("-inf")
    # reconciliation that found the gateway unavailable also makes a cycle degraded
    assert worker.degradation({"expiry": {}, "reconciliation": {"status": "completed", "gateway_health": "unavailable"}}) == ["reconciliation.gateway=unavailable"]
    assert worker.degradation({"expiry": {"expired": 4}, "reconciliation": {"status": "completed", "gateway_health": "ok"}}) == []
    assert worker.degradation({"expiry": {"error": 1, "aborted_gateway_outage": 2}}) == ["expiry.aborted_gateway_outage=2", "expiry.error=1"] or \
        sorted(worker.degradation({"expiry": {"error": 1, "aborted_gateway_outage": 2}})) == ["expiry.aborted_gateway_outage=2", "expiry.error=1"]


TESTS = [
    ("gateway timeouts / connection / service errors are classified, retried (read-only only) and logged without payloads", t_timeout_connection_and_service_errors_are_classified_retried_and_logged),
    ("malformed and unknown gateway responses change nothing and are on record", t_malformed_and_unknown_gateway_responses),
    ("a failing checkout is never retried", t_checkout_failure_is_never_retried),
    ("callback followed by a failing status query: event kept unprocessed, 503, clean retry", t_callback_then_status_query_failure_keeps_the_event_and_retries_cleanly),
    ("amount / currency / transaction-reference mismatches go to review with a reason", t_amount_currency_and_transaction_reference_mismatches_go_to_review),
    ("adapter conformance suite: simulator and BillDesk stub", t_adapter_conformance_suite_for_the_simulator_and_the_billdesk_stub),
    ("error classification unit checks", t_gateway_error_classification_unit),
    ("missed callback on an expired payment -> review case, never a credit", t_missed_callback_on_an_expired_payment_becomes_a_review_case_never_a_credit),
    ("reconciliation lookback is configurable and validated", t_reconciliation_lookback_is_configurable_and_validated),
    ("reconciliation does not guess a period outside development", t_reconciliation_does_not_guess_a_period_outside_development),
    ("a poisoned payment / unexpected error do not starve the batch", t_gateway_outage_in_a_batch_and_a_poisoned_payment_do_not_starve_the_rest),
    ("a gateway outage stops the batch early and changes nothing", t_a_gateway_outage_stops_the_batch_early_and_changes_nothing),
    ("reconciliation is idempotent; findings follow the facts", t_reconciliation_is_idempotent_and_findings_follow_the_facts),
    ("reconciliation tells a gateway outage from a failed payment", t_reconciliation_tells_a_gateway_outage_from_a_failed_payment),
    ("concurrent reconciliation passes are safe; a crashed pass is abandoned", t_concurrent_reconciliation_passes_are_safe),
    ("unprocessed callbacks, verified-unconfirmed and confirmed-not-admitted are reported", t_unprocessed_callbacks_verified_unconfirmed_and_unadmitted_are_reported),
    ("a second payment for a paid obligation stays in manual review", t_a_second_payment_for_a_paid_obligation_stays_in_manual_review),
    ("a held late success becomes a duplicate once the other payment is confirmed", t_a_held_late_success_becomes_a_duplicate_when_the_other_payment_is_confirmed),
    ("the database refuses a second confirmation even for a direct write", t_the_database_refuses_a_second_confirmation_even_for_a_direct_write),
    ("a rejected admission is reopened by a SAP admin; history preserved; nothing duplicated", t_a_rejected_admission_can_be_reopened_by_a_sap_admin_with_history_preserved),
    ("reopening preserves a confirmed payment; the admission can then be finalised", t_reopening_preserves_a_confirmed_payment_and_the_admission_can_then_be_finalised),
    ("reopening needs a SAP admin, a remark and a rejected admission", t_reopening_requires_a_sap_admin_a_remark_and_a_rejected_admission),
    ("reopening respects a closed window and re-validates the student", t_reopening_does_not_bypass_a_closed_window_or_failed_revalidation),
    ("concurrent reopening has one winner; a second reopening works", t_concurrent_reopening_has_exactly_one_winner_and_a_second_rejection_can_be_reopened_again),
    ("invalid worker configuration is rejected", t_invalid_worker_configuration_is_rejected),
    ("the worker refuses to start on an environment / marker mismatch", t_worker_refuses_to_start_on_an_environment_or_marker_mismatch),
    ("worker heartbeat, failure survival and staleness", t_worker_cycle_records_heartbeat_survives_failures_and_reports_staleness),
    ("restart recovery and concurrent workers resolve a backlog once", t_restart_recovery_and_concurrent_workers_resolve_a_backlog_once),
    ("graceful shutdown stops the loop", t_graceful_shutdown_stops_the_loop),
    ("a callback after administrator adjudication is recorded but never reopens the payment", t_a_callback_after_adjudication_is_recorded_but_does_not_reopen_the_payment),
    ("an unadjudicated late success still enters manual review", t_unadjudicated_late_success_still_enters_manual_review),
    ("callbacks racing the administrator's resolution have one coherent outcome", t_callbacks_racing_the_administrators_resolution_have_one_coherent_outcome),
    ("reopening takes the window lock and is serialised with closing the window", t_reopening_takes_the_window_lock_and_is_serialised_with_closing_the_window),
    ("a degraded worker cycle is reported as degraded, not successful", t_a_degraded_worker_cycle_is_reported_as_degraded_not_successful),
]

if __name__ == "__main__":
    entry("SAP Phase 3", TESTS)
