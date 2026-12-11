"""BillDesk adapter (SYM JOSE, Neo - Full Redirect): the JOSE module, Create Order / Retrieve Transaction against a MOCK BillDesk (httpx.MockTransport, no
network, no database), the startup guard, and the return endpoint's posted-`orderid` fallback. Keys below are dummies made up for the tests. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_billdesk_adapter"""
import asyncio
import base64
import re
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import sys
import traceback
from decimal import Decimal

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import settings
from app.core.sap.gateways import assert_safe_gateway_configuration, trace
from app.core.sap.gateways.base import (
    CheckoutRequest, GatewayNotConfigured, GatewayProtocolError, GatewayRejected, GatewayServiceError, STATUS_FAILED, STATUS_PENDING, STATUS_SUCCESS, STATUS_UNKNOWN,
)
from app.core.sap.gateways.billdesk import BillDeskGateway
from app.core.sap.gateways.billdesk_jose import Jose, JoseError

ENC_PW = "0123456789abcdef0123456789abcdef"            # 32 bytes (dummy)
SIGN_PW = "dummy-signing-password-for-tests-only"
KID, CLIENT = "KID-TEST", "client-test"
OTHER = Jose(key_id=KID, client_id=CLIENT, enc_password="fedcba9876543210fedcba9876543210", sign_password="another-signing-password")
HREF = "https://uat1.billdesk.com/u2/web/v1_2/sdk"
REF = "SAP-0123456789abcdef0123456789abcdef"
SECRETS = (ENC_PW, SIGN_PW, "RDATA-SECRET-VALUE", "OToken SECRET-AUTH")


def jose() -> Jose:
    return Jose(key_id=KID, client_id=CLIENT, enc_password=ENC_PW, sign_password=SIGN_PW)


def b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class Cfg:
    def __init__(self, **kw):
        self.kw, self.old = kw, {}

    def __enter__(self):
        for k, v in self.kw.items():
            self.old[k] = getattr(settings, k)
            setattr(settings, k, v)

    def __exit__(self, *a):
        for k, v in self.old.items():
            setattr(settings, k, v)


GOOD = dict(BILLDESK_ENV="uat", BILLDESK_MERCHANT_ID="MERC1", BILLDESK_CLIENT_ID=CLIENT, BILLDESK_KEY_ID=KID, BILLDESK_ENCRYPTION_PASSWORD=ENC_PW, BILLDESK_SIGNING_PASSWORD=SIGN_PW)


def order_response(**over) -> dict:
    d = {"objectid": "order", "orderid": REF, "bdorderid": "OAZY21S8GXAC", "mercid": "MERC1", "amount": "1500.00", "currency": "356", "status": "ACTIVE",
         "next_step": "redirect", "links": [
             {"href": "https://uat1.billdesk.com/u2/payments/ve1_2/orders/" + REF, "rel": "self", "method": "GET"},
             {"href": HREF, "rel": "redirect", "method": "POST", "valid_date": "2026-12-11T13:03:36+05:30",
              "parameters": {"mercid": "MERC1", "bdorderid": "OAZY21S8GXAC", "rdata": "RDATA-SECRET-VALUE"}, "headers": {"authorization": "OToken SECRET-AUTH"}}]}
    d.update(over)
    return d


def txn_response(**over) -> dict:
    d = {"objectid": "transaction", "transactionid": "U1230000041968", "orderid": REF, "mercid": "MERC1", "transaction_date": "2026-12-11T12:40:10+05:30",
         "amount": "1500.00", "surcharge": "2.00", "charge_amount": "1502.00", "currency": "356", "auth_status": "0300", "transaction_error_code": "TRS0000",
         "transaction_error_type": "success", "transaction_error_desc": "Transaction Successful", "payment_method_type": "netbanking", "bank_ref_no": "SHOULD-NOT-BE-KEPT"}
    d.update(over)
    return d


class Mock:
    """A mock BillDesk: records what it received (decrypted with the same keys) and answers with a JOSE token, a status code or garbage."""

    def __init__(self, answer, status=200, signer=None):
        self.answer, self.status, self.signer, self.seen = answer, status, signer or jose(), []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        body = jose().unprotect(req.content.decode())
        self.seen.append((req.url.path, dict(req.headers), body))
        if self.status != 200:
            return httpx.Response(self.status, text="error")
        if callable(self.answer):
            return httpx.Response(200, text=self.answer(body))
        return httpx.Response(200, text=self.signer.protect(self.answer) if isinstance(self.answer, dict) else self.answer)

    def gw(self) -> BillDeskGateway:
        return BillDeskGateway(transport=httpx.MockTransport(self))


def req(**over) -> CheckoutRequest:
    kw = dict(merchant_order_ref=REF, amount=Decimal("1500"), currency="INR", description="fee", return_url="https://api.example/return?ref=" + REF,
              callback_url="https://api.example/cb", client_ip="203.0.113.7", user_agent="Mozilla/5.0 (X11; Linux x86_64) Firefox/120.0", accept_header="text/html,application/xhtml+xml")
    kw.update(over)
    return CheckoutRequest(**kw)


async def raises(exc, coro):
    try:
        await coro
    except exc as e:
        for s in SECRETS:
            assert s not in str(e), "an exception must never carry key or token material"
        return e
    raise AssertionError(f"expected {exc.__name__}")


# ── JOSE ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def t_jose_round_trip_and_wire_format():
    j = jose()
    tok = j.protect({"a": "b", "n": 1})
    assert j.unprotect(tok) == {"a": "b", "n": 1}
    h, p, sig = tok.split(".")
    assert json.loads(b64d(h)) == {"alg": "HS256", "kid": KID, "clientid": CLIENT}
    assert hmac.compare_digest(b64d(sig), hmac.new(SIGN_PW.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()), "JWS is HMAC-SHA256 over header.payload"
    jwe = b64d(p).decode()
    jh, ek, iv, ct, tag = jwe.split(".")
    assert json.loads(b64d(jh)) == {"alg": "dir", "enc": "A256GCM", "kid": KID, "clientid": CLIENT} and ek == ""
    assert len(b64d(iv)) == 12 and len(b64d(tag)) == 16
    # independent decryption (RFC 7516: AAD = ASCII of the protected header, key = password bytes)
    assert json.loads(AESGCM(ENC_PW.encode()).decrypt(b64d(iv), b64d(ct) + b64d(tag), jh.encode())) == {"a": "b", "n": 1}
    assert j.protect({"a": "b"}) != j.protect({"a": "b"}), "a fresh IV every time"


def t_jose_rejects_tampering_wrong_keys_and_algorithms():
    j = jose()
    tok = j.protect({"x": 1})
    h, p, s = tok.split(".")
    for bad in (f"{h}.{p}.{b64e(b'0' * 32)}", f"{h}.{b64e(b'zzz')}.{s}", tok + "A", "a.b", "", "....", f"{h}.{p}"):
        try:
            j.unprotect(bad)
        except JoseError:
            continue
        raise AssertionError(f"accepted {bad[:30]!r}")
    try:
        OTHER.unprotect(tok)
    except JoseError:
        pass
    else:
        raise AssertionError("a token signed with other keys was accepted")
    for alg in ("none", "HS512", "RS256", "PS256"):                                    # only HS256 is ever accepted
        hh = b64e(json.dumps({"alg": alg, "kid": KID}).encode())
        sig = b64e(hmac.new(SIGN_PW.encode(), f"{hh}.{p}".encode(), hashlib.sha256).digest())
        try:
            j.unprotect(f"{hh}.{p}.{sig}")
        except JoseError as e:
            assert "algorithm" in str(e)
        else:
            raise AssertionError(f"alg {alg} accepted")
    # a correctly SIGNED token whose JWE was tampered (or uses another enc) must fail decryption, after the signature check
    jwe = b64d(p).decode().split(".")
    for tampered in (".".join(jwe[:3] + [b64e(b"x" * len(b64d(jwe[3])))] + jwe[4:]), ".".join([b64e(json.dumps({"alg": "dir", "enc": "A128GCM"}).encode())] + jwe[1:])):
        pp = b64e(tampered.encode())
        sig = b64e(hmac.new(SIGN_PW.encode(), f"{h}.{pp}".encode(), hashlib.sha256).digest())
        try:
            j.unprotect(f"{h}.{pp}.{sig}")
        except JoseError:
            pass
        else:
            raise AssertionError("a tampered JWE was accepted")


def t_jose_key_validation():
    for kw in (dict(enc_password="short"), dict(enc_password="é" * 17), dict(sign_password=""), dict(key_id=""), dict(client_id="")):
        args = dict(key_id=KID, client_id=CLIENT, enc_password=ENC_PW, sign_password=SIGN_PW)
        args.update(kw)
        try:
            Jose(**args)
        except JoseError:
            continue
        raise AssertionError(kw)


# ── Create Order ────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_create_checkout_builds_the_documented_order_and_returns_the_form_post():
    m = Mock(order_response())
    with Cfg(**GOOD), trace.bind(trace.new_trace_id()):
        inst = await m.gw().create_checkout(req())
    path, headers, body = m.seen[0]
    assert path == "/u2/payments/ve1_2/orders/create"
    assert headers["content-type"] == "application/jose" and headers["accept"] == "application/jose"
    assert 0 < len(headers["bd-traceid"]) <= 35 and headers["bd-traceid"].isalnum() and re.fullmatch(r"\d{14}", headers["bd-timestamp"])
    assert body["mercid"] == "MERC1" and body["orderid"] == REF and body["amount"] == "1500.00" and body["currency"] == "356" and body["itemcode"] == "DIRECT"
    assert body["ru"] == "https://api.example/return?ref=" + REF
    assert body["order_date"].endswith("+05:30") and len(body["order_date"]) == 25
    assert body["device"] == {"init_channel": "internet", "ip": "203.0.113.7", "user_agent": "Mozilla/5.0 (X11; Linux x86_64) Firefox/120.0", "accept_header": "text/html,application/xhtml+xml"}
    assert inst.kind == "billdesk_ace" and inst.url == "https://uat1.billdesk.com/merchant-uat/websdk/shared/billdesksdk.esm.js"
    assert dict(inst.fields) == {"merchantId": "MERC1", "bdOrderId": "OAZY21S8GXAC", "authToken": "OToken SECRET-AUTH", "returnUrl": "https://api.example/return?ref=" + REF}
    assert "RDATA-SECRET-VALUE" not in json.dumps(dict(inst.fields)), "rdata is not part of the ACE contract"
    assert inst.gateway_order_ref == "OAZY21S8GXAC" and inst.valid_until is not None and inst.valid_until.utcoffset() is not None
    assert dict(inst.fields)["returnUrl"] == body["ru"], "returnUrl must equal the ru sent to Create Order"


async def t_create_checkout_refuses_bad_or_unsafe_answers():
    async def run(answer, **kw):
        with Cfg(**GOOD):
            return await Mock(answer).gw().create_checkout(req(**kw))
    links = order_response()["links"]
    evil = json.loads(json.dumps(links))
    for mutate in (lambda l: l[1]["headers"].pop("authorization"), lambda l: l[1].pop("headers"), lambda l: l[1]["headers"].update(authorization="SECRET-AUTH"),
                   lambda l: l[1]["headers"].update(authorization="Bearer SECRET-AUTH"), lambda l: l[1]["headers"].update(authorization="OToken "),
                   lambda l: l[1]["headers"].update(authorization="OToken two parts"), lambda l: l[1]["headers"].update(authorization=123),
                   lambda l: l[1]["parameters"].update(bdorderid="OTHER"), lambda l: l.pop(1), lambda l: l[1].update(rel="self")):
        ls = json.loads(json.dumps(links))
        mutate(ls)
        await raises(GatewayProtocolError, run(order_response(links=ls)))
    # wrong merchant / order / status / amount / currency, missing or empty bdorderid
    for over in (dict(orderid="SAP-someone-else"), dict(mercid="EVIL"), dict(status="CLOSED"), dict(bdorderid=""), dict(bdorderid=None), dict(amount="1.00"),
                 dict(amount=None), dict(amount="abc"), dict(currency="840"), dict(currency=None)):
        await raises(GatewayProtocolError, run(order_response(**over)))
    try:
        await run(order_response(links=[{"rel": "redirect", "headers": {"authorization": "Bearer SECRET-AUTH"}}]))
    except GatewayProtocolError as e:
        assert "SECRET-AUTH" not in str(e) and "SECRET-AUTH" not in repr(e), "the token never reaches an exception message"
    await raises(GatewayProtocolError, run("not a jose token"))
    await raises(GatewayProtocolError, run(OTHER.protect(order_response())))                 # signed with other keys
    del evil


async def t_ace_sdk_url_follows_the_environment():
    with Cfg(**GOOD):
        uat = await Mock(order_response()).gw().create_checkout(req())
    with Cfg(**{**GOOD, "BILLDESK_ENV": "prod"}):
        prod = await Mock(order_response()).gw().create_checkout(req())
    assert uat.url == "https://uat1.billdesk.com/merchant-uat/websdk/shared/billdesksdk.esm.js"
    assert prod.url == "https://pay.billdesk.com/websdk/shared/billdesksdk.esm.js"


async def t_create_checkout_validates_amount_currency_and_the_device_before_any_call():
    m = Mock(order_response())
    with Cfg(**GOOD):
        gw = m.gw()
        for kw in (dict(amount=Decimal("0.50")), dict(amount=Decimal("0")), dict(amount=Decimal("1.234")), dict(amount=Decimal("123456789")), dict(currency="USD"),
                   dict(client_ip=None), dict(client_ip="not-an-ip"), dict(client_ip="2001:db8::1"), dict(user_agent=None), dict(user_agent="short")):
            await raises(GatewayRejected, gw.create_checkout(req(**kw)))
        assert m.seen == [], "nothing is sent when the request is not acceptable to BillDesk"
        await gw.create_checkout(req(client_ip="::ffff:198.51.100.9", accept_header=None, user_agent="U" * 400))
        d = m.seen[0][2]["device"]
        assert d["ip"] == "198.51.100.9", "an IPv4-mapped address is sent as IPv4"
        assert len(d["user_agent"]) == 255 and len(d["accept_header"]) >= 10, "user agent truncated to 255; an Accept header of at least 10 characters is always sent"


# ── Retrieve Transaction ────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_query_status_maps_only_the_documented_codes():
    expect = {"0300": STATUS_SUCCESS, "0002": STATUS_PENDING, "0399": STATUS_PENDING, "0001": STATUS_UNKNOWN, "0398": STATUS_UNKNOWN, "": STATUS_UNKNOWN}
    for code, want in expect.items():
        m = Mock(txn_response(auth_status=code))
        with Cfg(**GOOD):
            st = await m.gw().query_status(REF)
        assert st.status == want, (code, st.status)
        assert st.merchant_order_ref == REF and st.order_closed is None, "BillDesk never says an order is closed"
        assert st.attempt_failed is (code == "0399"), "only 0399 is a failed ATTEMPT (pending, never failed outright)"
        path, headers, body = m.seen[0]
        assert path == "/u2/payments/ve1_2/transactions/get" and body == {"mercid": "MERC1", "orderid": REF}
    with Cfg(**GOOD):
        st = await Mock(txn_response()).gw().query_status(REF)
    assert st.amount == Decimal("1500.00"), "the amount, not the surcharge-inclusive charge_amount"
    assert st.currency == "INR" and st.gateway_txn_ref == "U1230000041968" and st.raw_status == "0300" and st.transaction_date is not None
    assert "bank_ref_no" not in st.sanitized and st.sanitized["auth_status"] == "0300" and len(st.raw_sha256) == 64


async def t_bd_timestamp_is_yyyymmddhhmmss_in_kolkata_for_both_endpoints():
    ist = timezone(timedelta(hours=5, minutes=30))
    both = lambda body: jose().protect(order_response() if "amount" in body else txn_response())       # answers whichever endpoint is hit
    for call in (lambda gw: gw.create_checkout(req()), lambda gw: gw.query_status(REF)):
        m = Mock(both)
        before = datetime.now(ist).replace(tzinfo=None, microsecond=0)
        with Cfg(**GOOD):
            await call(m.gw())
        after = datetime.now(ist).replace(tzinfo=None) + timedelta(seconds=1)
        path, headers, _ = m.seen[0]
        stamp = headers["bd-timestamp"]
        assert re.fullmatch(r"\d{14}", stamp), stamp
        parsed = datetime.strptime(stamp, "%Y%m%d%H%M%S")
        assert before <= parsed <= after, (stamp, before, after)                              # wall-clock time in +05:30, not UTC
        utc_now = datetime.now(timezone.utc).replace(tzinfo=None)
        assert abs((parsed - utc_now) - timedelta(hours=5, minutes=30)) < timedelta(seconds=5), "the stamp is 5h30 ahead of UTC"
        assert path.endswith(("orders/create", "transactions/get")), path


async def t_no_transaction_for_an_order_is_pending_not_an_error():
    nf = json.dumps({"status": 404, "error_type": "not_found_error", "error_code": "TRNFE0001", "message": "Transaction not found"}).encode()

    async def ask(status, body):
        gw = BillDeskGateway(transport=httpx.MockTransport(lambda r: httpx.Response(status, content=body)))
        with Cfg(**GOOD):
            return await gw.query_status(REF)
    st = await ask(404, nf)
    assert st.status == "pending" and st.no_transaction and not st.attempt_failed and st.order_closed is None and st.gateway_txn_ref is None and st.amount is None
    other = json.dumps({"error_type": "not_found_error", "error_code": "TRNFE0002"}).encode()
    await raises(GatewayRejected, ask(404, other))                                                       # any other 404 stays an error
    await raises(GatewayRejected, ask(403, nf))                                                          # only a 404 means "no transaction"
    await raises(GatewayRejected, ask(404, b"not json"))
    await raises(GatewayServiceError, ask(500, nf))


async def t_non_2xx_diagnostics_are_sanitised():
    secret_msg = "student Ravi Kumar paid 1500 with RDATA-SECRET-VALUE using " + ENC_PW
    cases = [
        (403, json.dumps({"status": 403, "error_type": "inaccessable_resource_error", "error_code": "GNIAE0002", "message": secret_msg}).encode(), "403 GNIAE0002 inaccessable_resource_error", GatewayRejected),
        (422, json.dumps({"error_code": "GNAVE0001", "message": secret_msg, "extra": {"orderid": REF}}).encode(), "422 GNAVE0001", GatewayRejected),
        (500, json.dumps({"error_type": "api_processing_error", "error_code": "AUAPE0001"}).encode(), "500 AUAPE0001 api_processing_error", GatewayServiceError),
        (400, json.dumps({"error_code": "bad code; DROP TABLE", "error_type": "x" * 80}).encode(), "400", GatewayRejected),        # not plain identifiers: only the status survives
        (400, json.dumps({"error_code": 12345, "error_type": ["a"]}).encode(), "400", GatewayRejected),
        (400, json.dumps(["not", "an", "object"]).encode(), "400", GatewayRejected),
        (403, b"{ this is not json", "403", GatewayRejected),                                                                      # malformed
        (403, b"", "403", GatewayRejected),                                                                                         # empty
        (502, b"<html><body>Bad gateway RDATA-SECRET-VALUE</body></html>", "502", GatewayServiceError),                            # non-JSON
        (403, b"\xff\xfe\x00garbage", "403", GatewayRejected),                                                                     # not even text
        (403, b"x" * 200000, "403", GatewayRejected),                                                                               # oversized
        (403, OTHER.protect({"error_code": "FORGED01"}).encode(), "403", GatewayRejected),                                          # a JOSE token that does not verify is ignored
        (403, jose().protect({"error_type": "api_validation_error", "error_code": "GNAVE0001", "message": secret_msg}).encode(), "403 GNAVE0001 api_validation_error", GatewayRejected),
    ]
    for status, body, want, exc in cases:
        gw = BillDeskGateway(transport=httpx.MockTransport(lambda r, s=status, b=body: httpx.Response(s, content=b)))
        with Cfg(**GOOD):
            e = await raises(exc, gw.query_status(REF))
        assert e.detail == want, (status, e.detail, want)
        for leaked in ("Ravi", "RDATA", ENC_PW, SIGN_PW, "message", "DROP", "orderid", "FORGED01", REF):
            assert leaked not in (e.detail or "") and leaked not in str(e), (leaked, e.detail, str(e))
    gw = BillDeskGateway(transport=httpx.MockTransport(lambda r: httpx.Response(403, content=b'{"error_code":"GNIAE0002"}')))
    with Cfg(**GOOD):
        e = await raises(GatewayRejected, gw.create_checkout(req()))
    assert e.detail == "403 GNIAE0002", "Create Order failures carry the same diagnostics"


def t_check_device_accepts_only_what_billdesk_can_take():
    gw = BillDeskGateway()
    ok_ua, ok_acc = "Mozilla/5.0 (X11; Linux x86_64) Firefox/120.0", "text/html,application/xhtml+xml"
    for ip in ("203.0.113.7", "::ffff:198.51.100.9", " 8.8.8.8 "):
        gw.check_device(ip, ok_ua, ok_acc)
    gw.check_device("203.0.113.7", ok_ua, None)                           # a missing Accept header gets a conforming default
    for ip in (None, "", "garbage", "2001:db8::1", "fe80::1%eth0", "::1", "1.2.3.4.5", "999.1.1.1"):
        try:
            gw.check_device(ip, ok_ua, ok_acc)
        except GatewayRejected:
            continue
        raise AssertionError(f"accepted ip {ip!r}")
    for ua in (None, "", "short", "         "):
        try:
            gw.check_device("203.0.113.7", ua, ok_acc)
        except GatewayRejected:
            continue
        raise AssertionError(f"accepted user agent {ua!r}")
    gw.check_device("203.0.113.7", "U" * 5000, "A" * 5000)                 # over-long values are truncated, not refused


async def t_query_status_refuses_a_response_for_another_order_or_garbage():
    for answer in (txn_response(orderid="SAP-other"), txn_response(mercid="EVIL"), txn_response(amount="abc"), "garbage"):
        with Cfg(**GOOD):
            await raises(GatewayProtocolError, Mock(answer).gw().query_status(REF))


async def t_http_failures_are_classified_and_carry_no_secrets():
    for status, exc in ((500, GatewayServiceError), (503, GatewayServiceError), (403, GatewayRejected), (400, GatewayRejected), (409, GatewayRejected)):
        with Cfg(**GOOD):
            await raises(exc, Mock({}, status=status).gw().query_status(REF))

    def boom(request):
        raise httpx.ConnectError("refused")
    with Cfg(**GOOD):
        e = await raises(Exception, BillDeskGateway(transport=httpx.MockTransport(boom)).query_status(REF))
    assert e.kind == "connection"


async def t_unconfigured_and_unsupported_operations_fail_closed():
    gw = BillDeskGateway()
    for call in (lambda: gw.create_checkout(None), lambda: gw.query_status(REF)):
        with Cfg(BILLDESK_MERCHANT_ID="", BILLDESK_CLIENT_ID="", BILLDESK_KEY_ID="", BILLDESK_ENCRYPTION_PASSWORD="", BILLDESK_SIGNING_PASSWORD=""):
            await raises(GatewayNotConfigured, call())
    with Cfg(**dict(GOOD, BILLDESK_ENCRYPTION_PASSWORD="too short")):
        await raises(GatewayNotConfigured, gw.query_status(REF))
    with Cfg(**dict(GOOD, BILLDESK_ENV="sandbox")):
        await raises(GatewayNotConfigured, gw.query_status(REF))
    from app.core.sap.gateways.base import InvalidCallback, RefundRequest
    try:
        gw.verify_callback(b"{}", {}, {})
    except GatewayNotConfigured:
        pass
    else:
        raise AssertionError("there is no webhook: a callback must never be accepted")
    await raises(GatewayNotConfigured, gw.create_refund(RefundRequest("R1", REF, "T", None, Decimal("1"), Decimal("1"), "INR")))
    await raises(GatewayNotConfigured, gw.query_refund("R1"))
    del InvalidCallback


async def t_adapter_passes_the_conformance_contract_against_a_mock():
    sys.path.insert(0, ".")
    from tests import sap_adapter_conformance as conf
    with Cfg(**GOOD):
        gw = Mock({}, status=403).gw()                                   # "unknown order" is a rejected request here: a GatewayError, which the contract allows
        for body in conf.GARBAGE:
            try:
                gw.verify_callback(body, {}, {})
            except GatewayNotConfigured:
                continue
            raise AssertionError("callback accepted")
        await raises(Exception, gw.query_status("NO-SUCH-ORDER-REF"))


# ── startup guard ───────────────────────────────────────────────────────────────────────────────────────────────────────────

def t_startup_guard_for_billdesk():
    base = dict(SAP_PAYMENT_GATEWAY="billdesk", SAP_PAYMENT_EXPIRY_MINUTES=35, SAP_PAYMENT_RECONCILIATION_DAYS=7)

    def refused(contains, **kw):
        with Cfg(**{**base, **GOOD, **kw}):
            try:
                assert_safe_gateway_configuration()
            except RuntimeError as e:
                assert contains in str(e), str(e)
                for s in SECRETS:
                    assert s not in str(e)
                return
        raise AssertionError(f"startup accepted: {kw}")

    refused("BILLDESK_MERCHANT_ID", ENVIRONMENT="development", BILLDESK_MERCHANT_ID="")
    refused("BILLDESK_SIGNING_PASSWORD", ENVIRONMENT="development", BILLDESK_SIGNING_PASSWORD=" ")
    refused("exactly 32 bytes", ENVIRONMENT="development", BILLDESK_ENCRYPTION_PASSWORD="short")
    refused("must be 'uat' or 'prod'", ENVIRONMENT="development", BILLDESK_ENV="sandbox")
    refused("does not match", ENVIRONMENT="production", BILLDESK_ENV="uat")                # production never talks to UAT
    refused("does not match", ENVIRONMENT="staging", BILLDESK_ENV="prod")                  # and prod hosts only in production
    refused("does not match", ENVIRONMENT="development", BILLDESK_ENV="prod")
    for env, bd in (("development", "uat"), ("staging", "uat"), ("production", "prod")):
        with Cfg(**{**base, **GOOD, "ENVIRONMENT": env, "BILLDESK_ENV": bd}):
            assert_safe_gateway_configuration()


# ── the return endpoint: posted orderid is only a fallback lookup ─────────────────────────────────────────────────────────

async def t_return_post_uses_the_posted_orderid_only_when_the_query_has_no_reference():
    from fastapi import FastAPI
    from app.api.v1.endpoints import sap_payments_public as ep
    from app.core.sap import verification
    from app.db.base import get_db
    seen = []

    async def fake_handle(db, gateway, ref):
        seen.append(ref)
    app = FastAPI()
    app.include_router(ep.router)
    app.dependency_overrides[get_db] = lambda: None
    orig = verification.handle_return
    verification.handle_return = fake_handle
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            async def post(url, **kw):
                # BillDesk ACE (childWindow): a minimal page that closes the window, never a redirect to the status page, never the posted data
                r = await c.post(url, follow_redirects=False, **kw)
                assert r.status_code == 200 and r.headers["content-type"].startswith("text/html"), r.status_code
                assert 'onload="window.close();"' in r.text and "location" not in r.headers and "transaction_response" not in r.text
                assert r.headers["cache-control"] == "no-store"
                assert "/sap/admission" in r.text and "#0D6E6E" in r.text and "ENC.SECRET" not in r.text and "SAP-OTHER" not in r.text, "SAP-styled, a link back, nothing from the request"
                return r
            await post("/sap/payments/return/billdesk", data={"orderid": REF, "transaction_response": "x.y.z"})
            assert seen[-1] == REF
            await post("/sap/payments/return/billdesk", data={"orderid": REF})
            assert seen.count(REF) == 2, "a duplicate return POST is handled again (verification itself is idempotent and rate-limited)"
            r = await c.post("/sap/payments/return/simulator?ref=" + REF, follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"].endswith("/sap/payments/return?ref=" + REF), "other gateways still redirect"
            r = await c.get("/sap/payments/return/billdesk?ref=" + REF, follow_redirects=False)
            assert r.status_code == 303, "a plain GET return (not the SDK's POST) still goes to the status page"
            await post("/sap/payments/return/billdesk?ref=SAP-fromquery", data={"orderid": REF})
            assert seen[-1] == "SAP-fromquery", "a reference in the query string always wins; the body is not even read"
            await post("/sap/payments/return/billdesk", data={"terminal_state": "111"})
            assert seen[-1] == "", "a cancel return carries no orderid"
            await post("/sap/payments/return/billdesk", data={"orderid": "bad ref;<script>"})
            assert seen[-1] == "", "a malformed posted reference is ignored"
            await post("/sap/payments/return/billdesk", content=b"orderid=" + b"A" * 200000, headers={"content-type": "application/x-www-form-urlencoded"})
            assert seen[-1] == "", "an oversized body is refused, never parsed"
    finally:
        verification.handle_return = orig


TESTS = [(n, f) for n, f in sorted(globals().items()) if n.startswith("t_")]


async def main() -> int:
    failed = 0
    for name, fn in TESTS:
        try:
            r = fn()
            if asyncio.iscoroutine(r):
                await r
            print("PASS", name)
        except Exception:                                                  # noqa: BLE001
            failed += 1
            print("FAIL", name)
            traceback.print_exc()
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
