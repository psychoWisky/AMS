"""BillDesk Phase A corrections, end to end on the DISPOSABLE loopback database (tests/sap_harness.py): the `0399` = "latest attempt failed" state machine
(pending, never failed outright; closed as failed only after the payment's own closing time; late success still goes to review; student cancel and other
gateways unchanged), device validation BEFORE a payment row exists, and the sanitised non-2xx diagnostics reaching the attempt log but never a student.
No network and no BillDesk call: the BillDesk adapter talks to a mock transport; the simulator drives the state machine. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.run_on_disposable tests.test_billdesk_phase_a"""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
import json
import uuid
from datetime import timedelta

import httpx

from app.core.config import settings
from app.core.sap import expiry, reconciliation, verification
from app.core.sap import gateways
from app.core.sap.gateways.billdesk import BillDeskGateway
from app.core.sap.gateways.billdesk_jose import Jose

ENC_PW, SIGN_PW = "0123456789abcdef0123456789abcdef", "dummy-signing-password-for-tests-only"
GOOD = dict(BILLDESK_ENV="uat", BILLDESK_MERCHANT_ID="MERC1", BILLDESK_CLIENT_ID="client-test", BILLDESK_KEY_ID="KID-TEST",
            BILLDESK_ENCRYPTION_PASSWORD=ENC_PW, BILLDESK_SIGNING_PASSWORD=SIGN_PW)
UA = "Mozilla/5.0 (X11; Linux x86_64) Firefox/120.0"


# ── helpers ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def payable(key, **kw) -> dict:
    sc = await H.scenario(key, **kw)
    await H.to_payable(sc)
    return sc


async def online(sc) -> dict:
    r = await H.start_online(sc)
    assert r.status_code == 201, r.text
    return r.json()


async def status(pid):
    return await H.scalar("select status from ams_sap_payments where id = :p", p=pid)


async def reason(pid):
    return await H.scalar("select review_reason from ams_sap_payments where id = :p", p=pid)


async def history(pid):
    return [r[0] for r in (await H.sql("select to_status from ams_sap_payment_status_history where payment_id = :p order by seq", p=pid)).all()]


async def backdate(pid, minutes=5):
    await H.sql("update ams_sap_payments set expires_at = now() - make_interval(mins => :m) where id = :p", m=minutes, p=pid)


async def verify(pid, **kw):
    async with H.AsyncSessionLocal() as db:
        return await verification.verify_on_demand(db, pid, "system", force=True, **kw)


async def sweep():
    # a payment polled a moment ago is rescheduled (age-based backoff); make every in-flight one due so the sweep looks at it NOW
    await H.sql("update ams_sap_payments set next_reconcile_at = null where status in ('created','initiated','pending')")
    async with H.AsyncSessionLocal() as db:
        return await expiry.sweep(db, 50)


async def recon():
    return await reconciliation.run_reconciliation("admin", recheck_after=timedelta(0))


async def verifications(pid, outcome=None):
    q = "select count(*) from ams_sap_gateway_verifications where payment_id = :p" + (" and outcome = :o" if outcome else "")
    return await H.scalar(q, p=pid, o=outcome)


# ── the 0399 state machine (simulator: `fail_attempt` = pending + attempt_failed, order state unknown) ────────────────────────

async def t_repeated_failed_attempts_keep_the_payment_open_and_never_fail_it_early():
    sc = await payable("pa1")
    p = await online(sc)
    H.simulator().fail_attempt(p["ref"])
    for _ in range(3):                                              # the same 0399-like answer, again and again
        assert await verify(p["id"]) == "pending_after_failed_attempt"
    assert await status(p["id"]) == "initiated", "not moved to pending (so the student can still cancel) and certainly not failed"
    assert await history(p["id"]) == ["created", "initiated"]
    assert await verifications(p["id"]) == 0, "no evidence row per poll"
    assert await H.scalar("select gateway_last_status from ams_sap_payments where id = :p", p=p["id"]) == "pending"
    await sweep()
    assert await status(p["id"]) == "initiated", "the sweep only looks at payments past their deadline"


async def t_a_success_after_a_failed_attempt_verifies_normally():
    sc = await payable("pa2")
    p = await online(sc)
    H.simulator().fail_attempt(p["ref"])
    assert await verify(p["id"]) == "pending_after_failed_attempt"
    H.simulator().set_outcome(p["ref"], "success")                  # the student paid on the second attempt of the same order
    assert await verify(p["id"]) == "verified"
    assert await status(p["id"]) == "gateway_verified" and await reason(p["id"]) is None
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0, "verified only: confirmation stays an administrator's act"


async def t_the_payment_closes_as_failed_only_after_its_closing_time_and_a_late_success_still_goes_to_review():
    sc = await payable("pa3")
    p = await online(sc)
    H.simulator().fail_attempt(p["ref"])
    assert await verify(p["id"]) == "pending_after_failed_attempt"
    await backdate(p["id"])                                         # SAP's deadline has passed ...
    far = await H.scalar("select now() + interval '20 minutes'")
    await H.sql("update ams_sap_payments set gateway_valid_until = :d where id = :p", d=far, p=p["id"])
    await sweep()
    assert await status(p["id"]) == "initiated", "... but the gateway's own validity (later) has not: not closed yet"
    await H.sql("update ams_sap_payments set gateway_valid_until = now() - interval '1 minute' where id = :p", p=p["id"])
    out = await sweep()
    assert out.get("failed") == 1, out
    assert await status(p["id"]) == "failed" and (await history(p["id"]))[-1] == "failed"
    assert await verifications(p["id"], "not_success") == 1, "the failure evidence is recorded once, at closure"
    # a success that still arrives is NEVER lost or credited: it goes to review
    H.simulator().set_outcome(p["ref"], "success")
    await recon()
    assert await status(p["id"]) == "needs_review" and await reason(p["id"]) == "late_success_after_close"
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0
    assert (await history(p["id"]))[-2:] == ["failed", "needs_review"]


async def t_a_success_after_the_deadline_without_closure_is_a_late_success_review():
    sc = await payable("pa4")
    p = await online(sc)
    H.simulator().fail_attempt(p["ref"])
    assert await verify(p["id"]) == "pending_after_failed_attempt"
    await backdate(p["id"])
    H.simulator().set_outcome(p["ref"], "success")
    await sweep()
    assert await status(p["id"]) == "needs_review" and await reason(p["id"]) == "late_success_after_expiry"


async def t_the_student_can_still_cancel_while_the_failed_attempt_is_pending():
    sc = await payable("pa5")
    p = await online(sc)
    H.simulator().fail_attempt(p["ref"])
    assert await verify(p["id"]) == "pending_after_failed_attempt"
    r = await H.call("POST", f"/sap/student/payments/{p['id']}/cancel", sc["token"])
    assert r.status_code == 200, r.text
    assert await status(p["id"]) == "cancelled"
    assert (await H.start_online(sc)).status_code == 201, "and may start a new payment"
    H.simulator().set_outcome(p["ref"], "success")                  # a success on the cancelled order is still caught by the existing safeguard
    await recon()
    assert await status(p["id"]) == "needs_review"


async def t_no_transaction_keeps_the_payment_open_and_cancellable_and_expires_only_after_closing():
    nf = json.dumps({"status": 404, "error_type": "not_found_error", "error_code": "TRNFE0001", "message": "Transaction not found"}).encode()

    def handler(request):
        return order_ok(request) if request.url.path.endswith("/orders/create") else httpx.Response(404, content=nf)
    sc = await payable("pn1")
    sc2 = await payable("pn2")
    with BillDeskMode(handler):
        pid = (await start_from(sc, "203.0.113.7")).json()["id"]
        assert await verify(pid) == "pending_no_transaction" and await status(pid) == "initiated", "nobody has paid yet: nothing changes"
        assert await verifications(pid) == 0, "no verification row per poll"
        r = await H.call("POST", f"/sap/student/payments/{pid}/cancel", sc["token"])
        assert r.status_code == 200 and await status(pid) == "cancelled", r.text      # the student can cancel an order nobody paid
        pid2 = (await start_from(sc2, "203.0.113.7")).json()["id"]
        await backdate(pid2)                                                              # past SAP's deadline, but the gateway's validity (2099 in the mock) is not over
        assert await verify(pid2) == "pending_no_transaction" and await status(pid2) == "initiated", "not closed yet: never expired early"
        await H.sql("update ams_sap_payments set gateway_valid_until = now() - interval '1 minute' where id = :p", p=pid2)
        assert await verify(pid2) == "expired" and await status(pid2) == "expired", "past both deadlines with no transaction: expired"


async def t_other_gateway_behaviour_is_unchanged():
    sc = await payable("pa6")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "failed")                   # an ordinary (non-attempt) failure still fails immediately
    assert await verify(p["id"]) == "failed" and await status(p["id"]) == "failed"
    sc2 = await payable("pa7")
    p2 = await online(sc2)
    H.simulator().set_outcome(p2["ref"], "pending")                 # an ordinary pending still moves initiated -> pending
    assert await verify(p2["id"]) == "pending" and await status(p2["id"]) == "pending"
    await backdate(p2["id"])
    assert (await sweep()).get("expired") == 1, "order_closed=True and past the deadline still expires"
    sc3 = await payable("pa8")
    p3 = await online(sc3)
    H.simulator().set_outcome(p3["ref"], "pending")
    H.simulator().keep_open(p3["ref"])                              # cannot say it is closed (and NO failed attempt): never expires on its own
    assert await verify(p3["id"]) == "pending"
    await backdate(p3["id"])
    await sweep()
    assert await status(p3["id"]) == "pending"


# ── device validation happens BEFORE a payment row exists ─────────────────────────────────────────────────────────────────────

class BillDeskMode:
    """Select the BillDesk adapter (mock transport, no network) for one test and restore everything afterwards."""

    def __init__(self, handler):
        self.handler, self.saved = handler, {}

    def __enter__(self):
        for k, v in {**GOOD, "SAP_PAYMENT_GATEWAY": "billdesk"}.items():
            self.saved[k] = getattr(settings, k)
            setattr(settings, k, v)
        self.old = gateways._instances.pop("billdesk", None)
        gateways._instances["billdesk"] = BillDeskGateway(transport=httpx.MockTransport(self.handler))
        return self

    def __exit__(self, *a):
        gateways._instances.pop("billdesk", None)
        if self.old is not None:
            gateways._instances["billdesk"] = self.old
        for k, v in self.saved.items():
            setattr(settings, k, v)


def _jose() -> Jose:
    return Jose(key_id="KID-TEST", client_id="client-test", enc_password=ENC_PW, sign_password=SIGN_PW)


def order_ok(request: httpx.Request) -> httpx.Response:
    j = _jose()
    body = j.unprotect(request.content.decode())
    resp = {"objectid": "order", "orderid": body["orderid"], "bdorderid": "OAZY21S8GXAC", "mercid": body["mercid"], "amount": body["amount"], "currency": "356", "status": "ACTIVE", "links": [
        {"href": "https://uat1.billdesk.com/u2/web/v1_2/sdk", "rel": "redirect", "method": "POST", "valid_date": "2099-01-01T00:30:00+05:30",
         "parameters": {"mercid": body["mercid"], "bdorderid": "OAZY21S8GXAC", "rdata": "RDATA-SECRET-VALUE"}, "headers": {"authorization": "OToken SECRET-AUTH"}}]}
    return httpx.Response(200, text=j.protect(resp))


async def start_from(sc, client_host, headers=None, key=None):
    """POST the payment-start endpoint as a browser at `client_host`; the ASGI scope's client address is what uvicorn would resolve."""
    h = {"Authorization": f"Bearer {sc['token']}", "Idempotency-Key": key or uuid.uuid4().hex, "User-Agent": UA, "Accept": "text/html,application/xhtml+xml"}
    h.update(headers or {})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=H.app, client=(client_host, 51234)), base_url="http://test", timeout=60) as c:
        return await c.post(f"/api/v1/sap/student/obligations/{sc['obligation']}/payments/online", headers=h)


async def rows(sc):
    return await H.scalar("select count(*) from ams_sap_payments where obligation_id = :o", o=sc["obligation"])


async def t_an_unsupported_device_is_refused_before_any_payment_row_exists():
    def never(request):
        raise AssertionError("BillDesk must not be called for an unsupported device")
    sc = await payable("pd1")
    with BillDeskMode(never):
        for host, hdr in (("2001:db8::7", {}),                                            # native IPv6
                          ("2001:db8::7", {"X-Forwarded-For": "203.0.113.7", "X-Real-IP": "203.0.113.7", "Forwarded": "for=203.0.113.7"}),   # forwarded headers are NOT trusted
                          ("203.0.113.7", {"User-Agent": "short"})):                       # no usable browser identification
            r = await start_from(sc, host, hdr)
            assert r.status_code == 422, (host, r.status_code, r.text)
            assert "IPv4" in r.json()["detail"] and "BillDesk" not in r.text
        assert await rows(sc) == 0, "no payment attempt was created or committed"
        assert await H.scalar("select count(*) from ams_sap_gateway_attempts where gateway_code = 'billdesk'") == 0, "and the gateway was never called"
        assert await H.scalar("select count(*) from ams_sap_payment_status_history h join ams_sap_payments p on p.id = h.payment_id where p.obligation_id = :o", o=sc["obligation"]) == 0


async def t_a_supported_device_starts_the_payment_with_the_billdesk_adapter():
    seen = []

    def handler(request):
        seen.append(_jose().unprotect(request.content.decode())["device"])
        return order_ok(request)
    with BillDeskMode(handler):
        for host in ("203.0.113.7", "::ffff:198.51.100.9"):
            sc2 = await payable("pd2" + host[-1])
            r = await start_from(sc2, host, {"X-Forwarded-For": "6.6.6.6"})             # a spoofed header changes nothing
            assert r.status_code == 201, r.text
            body = r.json()
            assert body["checkout"]["kind"] == "billdesk_ace" and body["checkout"]["url"].startswith("https://uat1.billdesk.com/")
            assert body["checkout"]["fields"]["authToken"] == "OToken SECRET-AUTH" and r.headers["cache-control"] == "no-store"
            assert await status(body["id"]) == "initiated"
            assert await H.scalar("select gateway_order_ref from ams_sap_payments where id = :p", p=body["id"]) == "OAZY21S8GXAC"
        assert seen[0]["ip"] == "203.0.113.7" and seen[1]["ip"] == "198.51.100.9", seen
        assert all(d["user_agent"] == UA for d in seen)
        # an idempotent REPLAY (same key) from an IPv6 address returns the existing payment: nothing is created, so no device is needed
        sc3 = await payable("pd2r")
        first = await start_from(sc3, "203.0.113.7", key="replay-key-0001")
        assert first.status_code == 201 and first.json()["checkout"] is not None
        again = await start_from(sc3, "2001:db8::7", key="replay-key-0001")
        assert again.status_code == 201 and again.json()["checkout"] is None and again.json()["created"] is False, again.text
        assert await rows(sc3) == 1 and len(seen) == 3, "one payment, one Create Order per real start"


# ── sanitised diagnostics: attempt log yes, student never ────────────────────────────────────────────────────────────────────

async def t_a_billdesk_rejection_leaves_only_sanitised_diagnostics_and_the_student_sees_nothing():
    secret = "SECRET-MESSAGE-Ravi-Kumar-1500"
    body = json.dumps({"status": 403, "error_type": "inaccessable_resource_error", "error_code": "GNIAE0002", "message": secret}).encode()
    sc = await payable("pe1")
    with BillDeskMode(lambda request: httpx.Response(403, content=body)):
        r = await start_from(sc, "203.0.113.7")
    assert r.status_code == 502, r.text
    for leaked in ("GNIAE0002", "inaccessable", "403", secret, "BillDesk"):
        assert leaked not in r.text, f"the student response must not carry gateway details ({leaked})"
    pid = await H.scalar("select id from ams_sap_payments where obligation_id = :o", o=sc["obligation"])
    assert await status(pid) == "failed"
    row = (await H.sql("select outcome, error_class, status_seen from ams_sap_gateway_attempts where payment_id = :p and kind = 'checkout'", p=pid)).all()
    assert len(row) == 1 and row[0][0] == "rejected" and row[0][2] == "403 GNIAE0002 inaccessable_resource_error"[:40], row     # status + validated identifiers, cut to the column's 40 characters
    dump = json.dumps([list(r) for r in (await H.sql("select * from ams_sap_gateway_attempts where payment_id = :p", p=pid)).all()], default=str)
    assert secret not in dump and "Ravi" not in dump
    listing = (await H.call("GET", "/sap/student/payments", sc["token"])).text
    assert "GNIAE0002" not in listing and secret not in listing, "student payment views never carry gateway diagnostics"


TESTS = [
    ("repeated failed attempts keep the payment open and never fail it early", t_repeated_failed_attempts_keep_the_payment_open_and_never_fail_it_early),
    ("a success after a failed attempt verifies normally", t_a_success_after_a_failed_attempt_verifies_normally),
    ("closure as failed only after the closing time; a late success still goes to review", t_the_payment_closes_as_failed_only_after_its_closing_time_and_a_late_success_still_goes_to_review),
    ("a success after the deadline without closure is a late-success review", t_a_success_after_the_deadline_without_closure_is_a_late_success_review),
    ("the student can still cancel while the failed attempt is pending", t_the_student_can_still_cancel_while_the_failed_attempt_is_pending),
    ("other gateway behaviour is unchanged", t_other_gateway_behaviour_is_unchanged),
    ("an unsupported device is refused before any payment row exists", t_an_unsupported_device_is_refused_before_any_payment_row_exists),
    ("a supported device starts the payment with the BillDesk adapter", t_a_supported_device_starts_the_payment_with_the_billdesk_adapter),
    ("a BillDesk rejection leaves only sanitised diagnostics; the student sees nothing", t_a_billdesk_rejection_leaves_only_sanitised_diagnostics_and_the_student_sees_nothing),
    ("no transaction: open and cancellable, expires only after closing", t_no_transaction_keeps_the_payment_open_and_cancellable_and_expires_only_after_closing),
]

if __name__ == "__main__":
    entry("BillDesk Phase A", TESTS)
