"""SAP Phase 2, slice 5 — online payments (simulated gateway), offline evidence, administrator payment confirmation, database guards.

Run:  cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_payments"""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
import asyncio
import uuid

from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.config import settings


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


async def online(sc):
    r = await H.start_online(sc)
    assert r.status_code == 201, r.text
    sc["pay"] = r.json()
    return r.json()


async def admission(sc):
    return (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", sc["token"])).json()


async def verified(sc) -> dict:
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success")
    r = await H.deliver(p["ref"])
    assert r.status_code == 200 and r.json()["outcome"] == "verified", r.text
    return p


async def confirm(sc, pid, token=None):
    return await H.call("POST", f"/sap/admin/payments/{pid}/confirm", token or sc["admin"], json={})


async def history(pid):
    return [r[0] for r in (await H.sql("select to_status from ams_sap_payment_status_history where payment_id = :p order by seq", p=pid)).all()]


async def count(stmt, **p):
    return await H.scalar(stmt, **p)


async def t_online_initiation_idempotency_and_single_open_payment():
    sc = await payable("on1")
    url = f"/sap/student/obligations/{sc['obligation']}/payments/online"
    assert (await H.call("POST", url, sc["token"])).status_code == 422, "an Idempotency-Key is required"
    assert (await H.call("POST", url, sc["token"], headers={"Idempotency-Key": "short"})).status_code == 422
    key = uuid.uuid4().hex
    r1 = await H.call("POST", url, sc["token"], headers={"Idempotency-Key": key})
    assert r1.status_code == 201 and r1.json()["status"] == "initiated" and r1.json()["created"] is True, r1.text
    p = r1.json()
    assert p["is_simulated"] and p["ref"].startswith("SIM-") and p["checkout"]["kind"] == "simulator"
    assert p["amount"] == (await admission(sc))["obligation"]["total"], "full amount, never from the client"
    r2 = await H.call("POST", url, sc["token"], headers={"Idempotency-Key": key})
    assert r2.status_code == 201 and r2.json()["id"] == p["id"] and r2.json()["created"] is False, "same key, same payment"
    assert (await H.call("POST", url, sc["token"], headers={"Idempotency-Key": uuid.uuid4().hex})).status_code == 409, "one open payment per obligation"
    assert (await H.start_offline(sc)).status_code == 409, "offline blocked while an online payment is open"
    assert (await H.call("POST", f"/sap/student/obligations/{sc['obligation']}/payments/offline", sc["token"], headers={"Idempotency-Key": key})).status_code == 409, "key reused for another method"
    rs = await asyncio.gather(*[H.call("POST", url, sc["token"], headers={"Idempotency-Key": key}) for _ in range(6)])
    assert {r.json()["id"] for r in rs} == {p["id"]}, "concurrent replays of one key return one payment"
    assert await count("select count(*) from ams_sap_payments where obligation_id = :o", o=sc["obligation"]) == 1
    assert await history(p["id"]) == ["created", "initiated"]


async def t_gateway_success_only_reaches_gateway_verified():
    sc = await payable("on2")
    p = await verified(sc)
    assert await H.pay_status(sc, p["id"]) == "gateway_verified"
    v = await admission(sc)
    assert v["obligation"]["status"] == "issued" and v["status"] == "clearance_approved", "gateway success alone does not pay the obligation or advance the admission"
    assert v["payments"][0]["display_status"] == "verified_awaiting_confirmation"
    d = (await H.call("GET", f"/sap/admin/payments/{p['id']}", sc["admin"])).json()
    vf = d["verifications"][0]
    assert vf["outcome"] == "accepted" and vf["signature_valid"] is True and vf["status_query_status"] == "success" and vf["gateway_amount"] == p["amount"] and vf["raw_response_sha256"]
    ev = d["events"][0]
    assert ev["signature_state"] == "valid" and ev["raw_body_sha256"] and ev["outcome"] == "verified" and "secret" not in str(ev["payload"]).lower()
    assert d["confirmation"] is None and d["gateway_txn_ref"], "the transaction reference is retained while awaiting confirmation"
    assert await count("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0
    q = (await H.call("GET", "/sap/admin/payments?status=gateway_verified", sc["admin"])).json()
    assert p["id"] in {i["id"] for i in q["items"]}, "it appears in the confirmation queue"


async def t_callback_authentication_and_rejections():
    sc = await payable("on3")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success")
    assert (await H.deliver(p["ref"], bad_signature=True)).status_code == 400
    assert (await H.call("POST", "/sap/payments/callback/simulator", None, content=b"not json", headers={"x-sim-signature": "abc"})).status_code == 400
    assert (await H.call("POST", "/sap/payments/callback/simulator", None, content=b"{}")).status_code == 400, "no signature"
    assert await H.pay_status(sc, p["id"]) == "initiated", "nothing changed"
    # M3: rejected (unauthenticated) bodies are NOT persisted — an attacker cannot grow the event table
    assert await count("select count(*) from ams_sap_payment_events where signature_state = 'invalid' and gateway_code = 'simulator' and received_at >= :t", t=H.T0) == 0
    n_events = await count("select count(*) from ams_sap_payment_events")
    for _ in range(25):
        assert (await H.call("POST", "/sap/payments/callback/simulator", None, content=b'{"junk":1}', headers={"x-sim-signature": "bad"})).status_code in (400, 429)
    assert await count("select count(*) from ams_sap_payment_events") == n_events, "no unbounded growth from rejected callbacks"
    big = b"x" * (settings.SAP_CALLBACK_MAX_BYTES + 1)
    assert (await H.call("POST", "/sap/payments/callback/simulator", None, content=big)).status_code == 413
    assert (await H.call("POST", "/sap/payments/callback/unknowngw", None, content=b"{}")).status_code == 404
    body, hdr = H.simulator().build_callback(p["ref"])
    import json
    forged = json.dumps({**json.loads(body), "status": "success", "amount": "1.00"}).encode()
    assert (await H.call("POST", "/sap/payments/callback/simulator", None, content=forged, headers=hdr)).status_code == 400, "a tampered body fails its signature"
    unknown = json.dumps({"order": "SIM-nope", "txn": "t", "status": "success", "amount": "1.00", "currency": "INR"}).encode()
    r = await H.call("POST", "/sap/payments/callback/simulator", None, content=unknown, headers={"x-sim-signature": H.simulator().sign(unknown)})
    assert r.status_code == 200 and r.json()["outcome"] == "unknown_order"
    # a valid signature for an OFFLINE payment's reference is refused (the gateway may only touch its own payments)
    sc2 = await payable("on3b")
    off = (await H.start_offline(sc2)).json()
    body2 = json.dumps({"order": off["ref"], "txn": "t", "status": "success", "amount": off["amount"], "currency": "INR"}).encode()
    r = await H.call("POST", "/sap/payments/callback/simulator", None, content=body2, headers={"x-sim-signature": H.simulator().sign(body2)})
    assert r.status_code == 400 and await H.pay_status(sc2, off["id"]) == "awaiting_evidence"


async def t_duplicate_and_concurrent_callbacks_apply_once():
    sc = await payable("on4")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success")
    body, hdr = H.simulator().build_callback(p["ref"])
    r1 = await H.call("POST", "/sap/payments/callback/simulator", None, content=body, headers=hdr)
    r2 = await H.call("POST", "/sap/payments/callback/simulator", None, content=body, headers=hdr)
    assert r1.json()["outcome"] == "verified" and r2.json()["outcome"] == "duplicate", (r1.text, r2.text)
    assert await count("select count(*) from ams_sap_payment_events where payment_id = :p and event_kind = 'callback_success'", p=p["id"]) == 1, "an identical replay is stored once"
    for _ in range(3):
        assert (await H.deliver(p["ref"])).json()["outcome"] in ("duplicate_success",)
    assert (await history(p["id"])).count("gateway_verified") == 1
    sc2 = await payable("on4b")
    p2 = await online(sc2)
    H.simulator().set_outcome(p2["ref"], "success")
    rs = await asyncio.gather(*[H.deliver(p2["ref"]) for _ in range(8)])
    assert all(r.status_code == 200 for r in rs), [r.text for r in rs]
    assert (await history(p2["id"])).count("gateway_verified") == 1 and await H.pay_status(sc2, p2["id"]) == "gateway_verified"
    assert sorted(r.json()["outcome"] for r in rs).count("verified") == 1


async def t_failed_pending_cancelled_and_retry_keep_history():
    sc = await payable("on5")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "pending")
    assert (await H.deliver(p["ref"])).json()["outcome"] == "pending" and await H.pay_status(sc, p["id"]) == "pending"
    H.simulator().set_outcome(p["ref"], "failed")
    assert (await H.deliver(p["ref"])).json()["outcome"] == "failed" and await H.pay_status(sc, p["id"]) == "failed"
    v = await admission(sc)
    assert v["obligation"]["status"] == "issued" and v["obligation"]["payable"] is True, "a failed attempt can be retried"
    p2 = await online(sc)
    assert p2["id"] != p["id"]
    H.simulator().set_outcome(p2["ref"], "cancelled")
    assert (await H.deliver(p2["ref"])).json()["outcome"] == "cancelled"
    p3 = await verified(sc)
    assert await count("select count(*) from ams_sap_payments where obligation_id = :o", o=sc["obligation"]) == 3, "all attempts are retained"
    assert await H.pay_status(sc, p["id"]) == "failed" and await H.pay_status(sc, p2["id"]) == "cancelled" and await H.pay_status(sc, p3["id"]) == "gateway_verified"
    assert (await H.start_online(sc)).status_code == 409, "a verified payment awaiting confirmation blocks another payment"


async def t_amount_mismatch_and_out_of_order_events():
    sc = await payable("on6")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success", amount="1.00")
    assert (await H.deliver(p["ref"])).json()["outcome"] == "mismatch" and await H.pay_status(sc, p["id"]) == "needs_review"
    vf = (await H.call("GET", f"/sap/admin/payments/{p['id']}", sc["admin"])).json()["verifications"][0]
    assert vf["outcome"] == "mismatch" and vf["gateway_amount"] == "1.00"
    assert (await H.call("POST", f"/sap/admin/payments/{p['id']}/resolve-review", sc["admin"], json={"decision": "reinstate", "remark": "ok"})).status_code == 409, "a mismatch cannot be reinstated"
    assert (await H.call("POST", f"/sap/admin/payments/{p['id']}/resolve-review", sc["admin"], json={"decision": "fail", "remark": " "})).status_code == 422
    assert (await H.call("POST", f"/sap/admin/payments/{p['id']}/resolve-review", sc["admin"], json={"decision": "fail", "remark": "amount differs"})).json()["status"] == "failed"
    # success followed by a stale "pending" is ignored; a later "failed" for a verified payment is a contradiction
    sc2 = await payable("on6b")
    p2 = await verified(sc2)
    H.simulator().set_outcome(p2["ref"], "pending")
    assert (await H.deliver(p2["ref"])).json()["outcome"] == "ignored_stale" and await H.pay_status(sc2, p2["id"]) == "gateway_verified"
    H.simulator().set_outcome(p2["ref"], "failed")
    assert (await H.deliver(p2["ref"])).json()["outcome"] == "contradiction" and await H.pay_status(sc2, p2["id"]) == "needs_review"
    # late success after a failure goes to review; an administrator may reinstate it (the verification itself was accepted)
    sc3 = await payable("on6c")
    p3 = await online(sc3)
    H.simulator().set_outcome(p3["ref"], "failed")
    await H.deliver(p3["ref"])
    H.simulator().set_outcome(p3["ref"], "success")
    assert (await H.deliver(p3["ref"])).json()["outcome"] == "late_success_review" and await H.pay_status(sc3, p3["id"]) == "needs_review"
    assert (await confirm(sc3, p3["id"])).status_code == 409, "cannot confirm while in review"
    assert (await H.call("POST", f"/sap/admin/payments/{p3['id']}/resolve-review", sc3["admin"], json={"decision": "reinstate", "remark": "gateway confirms success"})).json()["status"] == "gateway_verified"
    assert (await confirm(sc3, p3["id"])).status_code == 200


async def t_missing_callback_and_browser_return_never_decide():
    sc = await payable("on7")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success")                       # the gateway succeeded but NEVER called back
    r = await H.call("GET", f"/sap/student/payments/by-ref/{p['ref']}", sc["token"])
    assert r.status_code == 200 and r.json()["status"] == "gateway_verified", "an authoritative status query recovers a missing callback"
    sc2 = await payable("on7b")
    p2 = await online(sc2)
    r = await H.call("GET", f"/sap/payments/return/simulator?ref={p2['ref']}&status=success&paid=true&txn=hack", None)
    assert r.status_code == 303 and "/sap/payments/return?ref=" in r.headers["location"] and "status" not in r.headers["location"]
    assert await H.pay_status(sc2, p2["id"]) == "pending", "the URL's 'success' is ignored; the authoritative status was still pending"
    H.simulator().set_outcome(p2["ref"], "success")
    await H.sql("update ams_sap_payments set last_verify_attempt_at = now() - interval '1 minute' where id = :p", p=p2["id"])
    await H.call("GET", f"/sap/payments/return/simulator?ref={p2['ref']}", None)
    assert await H.pay_status(sc2, p2["id"]) == "gateway_verified", "the return triggers a server-side verification"
    assert await count("select count(*) from ams_sap_payment_events where payment_id = :p and source = 'return'", p=p2["id"]) == 1
    assert (await H.call("GET", "/sap/payments/return/simulator?ref=<script>", None)).status_code == 303
    assert (await H.call("GET", "/sap/payments/return/nogateway?ref=x", None)).status_code == 404
    assert (await H.call("GET", f"/sap/student/payments/by-ref/{p['ref']}", (await H.scenario('on7c'))["token"])).status_code == 404, "another student's payment"


async def t_online_payment_needs_administrator_confirmation():
    sc = await payable("on8")
    p = await online(sc)
    assert (await confirm(sc, p["id"])).status_code == 409, "not yet verified"
    H.simulator().set_outcome(p["ref"], "success")
    await H.deliver(p["ref"])
    assert (await confirm(sc, p["id"], sc["token"])).status_code == 403, "a student cannot confirm"
    assert (await H.call("POST", f"/sap/admin/payments/{p['id']}/offline-review", sc["admin"], json={"decision": "confirm", "verified_against_records": True})).status_code == 404, "not an offline payment"
    r = await confirm(sc, p["id"])
    assert r.status_code == 200 and r.json() == {"payment_id": p["id"], "status": "confirmed", "already_confirmed": False}, r.text
    v = await admission(sc)
    assert v["obligation"]["status"] == "paid" and v["status"] == "awaiting_confirmation", "confirmation moves the admission to awaiting_confirmation only"
    assert v["confirmed_at"] is None and await count("select count(*) from ams_sap_student_progression where student_id = :u and cause = 'admission'", u=str(sc["uid"])) == 0
    again = await confirm(sc, p["id"])
    assert again.json()["already_confirmed"] is True and again.status_code == 200
    assert await count("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 1
    for _ in range(2):                                                    # late duplicate callbacks cannot credit or change anything
        assert (await H.deliver(p["ref"])).json()["outcome"] == "duplicate_success"
    d = (await H.call("GET", f"/sap/admin/payments/{p['id']}", sc["admin"])).json()
    assert d["confirmation"]["basis"] == "gateway_verification" and d["status"] == "confirmed" and d["confirmation"]["confirmed_by"] == str(H.U["adm1"])
    assert await count("select count(*) from ams_sap_fee_obligations where id = :o and status = 'paid'", o=sc["obligation"]) == 1
    assert await count("select count(*) from ams_audit_logs where action = 'sap.payment.confirm' and entity_id = :p", p=p["id"]) == 1
    assert (await H.start_online(sc)).status_code == 409, "the obligation is paid"


async def t_concurrent_confirmations_have_one_effect():
    sc = await payable("on9")
    p = await verified(sc)
    rs = await asyncio.gather(*[confirm(sc, p["id"]) for _ in range(6)])
    assert all(r.status_code == 200 for r in rs), [r.text for r in rs]
    assert sorted(r.json()["already_confirmed"] for r in rs).count(False) == 1
    assert await count("select count(*) from ams_sap_payment_confirmations where obligation_id = :o", o=sc["obligation"]) == 1
    assert (await history(p["id"])).count("confirmed") == 1


async def t_dev_simulator_endpoint_and_isolation():
    sc = await payable("sim")
    other = await payable("sim2")
    p = await online(sc)
    url = f"/sap/student/dev/simulator/{p['ref']}/outcome"
    assert (await H.call("POST", url, other["token"], json={"outcome": "success"})).status_code == 404, "only the owner drives their simulated payment"
    assert (await H.call("POST", url, sc["admin"], json={"outcome": "success"})).status_code == 403
    assert (await H.call("POST", url, sc["token"], json={"outcome": "success", "bad_signature": True})).json()["delivered"] == ["http_400"]
    assert (await H.call("POST", url, sc["token"], json={"outcome": "success", "deliver": False})).json()["delivered"] == []
    assert await H.pay_status(sc, p["id"]) == "initiated"
    r = await H.call("POST", url, sc["token"], json={"outcome": "success", "duplicates": 3})
    assert r.json()["delivered"] == ["verified", "duplicate", "duplicate"], r.text
    assert await H.pay_status(sc, p["id"]) == "gateway_verified" and (await admission(sc))["obligation"]["status"] == "issued", "still not confirmed"
    assert (await H.call("POST", url, sc["token"], json={"outcome": "bogus"})).status_code == 422


async def t_offline_receipt_alone_is_not_payment_and_return_resubmit_flow():
    sc = await payable("of1")
    st = sc["token"]
    p = (await H.start_offline(sc)).json()
    assert p["status"] == "awaiting_evidence" and p["method"] == "offline" and p["amount"] == (await admission(sc))["obligation"]["total"]
    rep = await H.call("POST", f"/sap/student/obligations/{sc['obligation']}/payments/offline", st, headers={"Idempotency-Key": "reuse-key-12345"})
    assert (await H.call("POST", f"/sap/student/obligations/{sc['obligation']}/payments/offline", st, headers={"Idempotency-Key": "reuse-key-12345"})).status_code in (201,) or rep.status_code == 409
    ev = f"/sap/student/payments/{p['id']}/evidence"
    assert (await H.call("POST", ev, st, files={"file": ("r.png", b"\x89PNG", "image/png")})).status_code == 400
    r = await H.call("POST", ev, st, files=H.pdf_file("rcpt1", "receipt1.pdf"), data={"declared_reference": "UTR-123", "note": "paid at bank"})
    assert r.status_code == 201 and r.json()["version"] == 1
    assert await H.pay_status(sc, p["id"]) == "awaiting_offline_review"
    v = await admission(sc)
    assert v["obligation"]["status"] == "issued" and v["status"] == "clearance_approved", "a receipt is not proof of payment"
    assert (await H.call("POST", ev, st, files=H.pdf_file("again"))).status_code == 409, "cannot upload while awaiting review"
    rv = f"/sap/admin/payments/{p['id']}/offline-review"
    assert (await H.call("POST", rv, st, json={"decision": "confirm", "verified_against_records": True})).status_code == 403
    for bad in (None, "", "  "):
        assert (await H.call("POST", rv, sc["admin"], json={"decision": "return", "remark": bad})).status_code == 422
        assert (await H.call("POST", rv, sc["admin"], json={"decision": "reject", "remark": bad})).status_code == 422
    assert (await H.call("POST", rv, sc["admin"], json={"decision": "confirm"})).status_code == 422, "the administrator must attest verification against records"
    assert (await H.call("POST", rv, sc["admin"], json={"decision": "bogus"})).status_code == 422
    r = await H.call("POST", rv, sc["admin"], json={"decision": "return", "remark": "The receipt is unreadable."})
    assert r.status_code == 200 and r.json()["status"] == "awaiting_evidence"
    pv = (await H.call("GET", "/sap/student/payments", st)).json()[0]
    assert pv["status"] == "awaiting_evidence" and pv["display_status"] == "returned_for_correction" and pv["latest_remark"] == "The receipt is unreadable."
    assert pv["status"] != "failed", "a returned proof is NOT a failed transaction"
    assert (await H.call("POST", rv, sc["admin"], json={"decision": "return", "remark": "x"})).status_code == 409
    r = await H.call("POST", ev, st, files=H.pdf_file("rcpt2", "receipt2.pdf"))
    assert r.status_code == 201 and r.json()["version"] == 2
    d = (await H.call("GET", f"/sap/admin/payments/{p['id']}", sc["admin"])).json()
    assert [e["version"] for e in d["evidence"]] == [1, 2] and d["evidence"][0]["review"]["decision"] == "returned" and d["evidence"][1]["review"] is None
    assert d["evidence"][0]["declared_reference"] == "UTR-123" and d["evidence"][0]["review"]["remark"] == "The receipt is unreadable."
    for e in d["evidence"]:
        assert (await H.call("GET", f"/sap/student/files/{e['file']['id']}", st)).status_code == 200, "every version stays available"
        assert (await H.call("GET", f"/sap/admin/files/{e['file']['id']}", sc["admin"])).status_code == 200
    r = await H.call("POST", rv, sc["admin"], json={"decision": "confirm", "verified_against_records": True, "remark": "Matches bank statement"})
    assert r.status_code == 200 and r.json() == {"payment_id": p["id"], "status": "confirmed", "already_confirmed": False}, r.text
    v = await admission(sc)
    assert v["obligation"]["status"] == "paid" and v["status"] == "awaiting_confirmation"
    d = (await H.call("GET", f"/sap/admin/payments/{p['id']}", sc["admin"])).json()
    assert d["confirmation"]["basis"] == "offline_records_review" and d["evidence"][1]["review"]["decision"] == "accepted" and d["evidence"][1]["review"]["verified_against_records"] is True
    assert (await H.call("POST", rv, sc["admin"], json={"decision": "confirm", "verified_against_records": True})).json()["already_confirmed"] is True, "one action, idempotent"
    assert await count("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 1
    assert (await history(p["id"])) == ["awaiting_evidence", "awaiting_offline_review", "awaiting_evidence", "awaiting_offline_review", "confirmed"]


async def t_offline_reject_cancel_and_isolation():
    sc = await payable("of2")
    other = await H.add_student(sc, "of2b")
    st = sc["token"]
    p = (await H.start_offline(sc)).json()
    assert (await H.call("POST", f"/sap/student/payments/{p['id']}/cancel", other["token"])).status_code == 404
    assert (await H.call("POST", f"/sap/student/payments/{p['id']}/evidence", other["token"], files=H.pdf_file("hijack"))).status_code == 404
    assert (await H.call("POST", f"/sap/student/payments/{p['id']}/cancel", st)).json()["status"] == "cancelled"
    p2 = (await H.start_offline(sc)).json()
    assert (await H.call("POST", f"/sap/student/payments/{p2['id']}/evidence", st, files=H.pdf_file("r"))).status_code == 201
    fid = (await H.call("GET", f"/sap/admin/payments/{p2['id']}", sc["admin"])).json()["evidence"][0]["file"]["id"]
    assert (await H.call("GET", f"/sap/student/files/{fid}", other["token"])).status_code == 404, "another student cannot read the proof"
    assert (await H.call("POST", f"/sap/student/payments/{p2['id']}/cancel", st)).status_code == 409, "no cancelling once under review"
    r = await H.call("POST", f"/sap/admin/payments/{p2['id']}/offline-review", sc["admin"], json={"decision": "reject", "remark": "No such payment in the bank records."})
    assert r.json()["status"] == "rejected"
    v = await admission(sc)
    assert v["obligation"]["status"] == "issued" and v["obligation"]["payable"] is True, "a rejected proof leaves the fee payable"
    assert (await H.start_offline(sc)).status_code == 201, "the student can start again"
    assert (await H.call("GET", f"/sap/admin/payments/{p2['id']}", other["token"])).status_code == 403
    assert (await H.call("GET", "/sap/student/payments", other["token"])).json() == []


async def t_database_payment_guards():
    sc = await payable("dbg")
    p = await verified(sc)
    pid = p["id"]
    await db_error("update ams_sap_payments set amount = 1 where id = :p", "immutable", p=pid)
    await db_error("update ams_sap_payments set merchant_order_ref = 'x' where id = :p", "immutable", p=pid)
    await db_error("delete from ams_sap_payments where id = :p", "cannot be deleted", p=pid)
    await db_error("update ams_sap_payments set status = 'failed' where id = :p", "invalid payment status change", p=pid)
    await db_error("update ams_sap_payments set status = 'confirmed' where id = :p", "confirmation record", p=pid)          # deferred check at COMMIT
    for tbl in ("ams_sap_payment_events", "ams_sap_payment_status_history", "ams_sap_gateway_verifications"):
        await db_error(f"delete from {tbl} where payment_id = :p", "", p=pid)
    await db_error("update ams_sap_payment_status_history set reason = 'x' where payment_id = :p", "append-only", p=pid)
    await db_error("update ams_sap_gateway_verifications set outcome = 'mismatch' where payment_id = :p", "append-only", p=pid)
    await db_error("update ams_sap_payment_events set outcome = 'x' where payment_id = :p and outcome is not null", "once", p=pid)
    await db_error("update ams_sap_payment_events set sanitized_payload = '{}'::jsonb where payment_id = :p", "immutable", p=pid)
    # a confirmation needs a confirmed payment and the right evidence of the SAME payment
    await db_error("insert into ams_sap_payment_confirmations (payment_id, obligation_id, confirmed_by, basis, evidence_id) select id, obligation_id, :u, 'offline_records_review', gen_random_uuid() from ams_sap_payments where id = :p", "", u=str(H.U["adm1"]), p=pid)
    r = await confirm(sc, pid)
    assert r.status_code == 200
    await db_error("update ams_sap_payment_confirmations set remark = 'edit' where payment_id = :p", "append-only", p=pid)
    await db_error("delete from ams_sap_payment_confirmations where payment_id = :p", "append-only", p=pid)
    await db_error("update ams_sap_payments set status = 'needs_review' where id = :p", "invalid payment status change", p=pid)       # confirmed is terminal
    await db_error("update ams_sap_fee_obligations set status = 'cancelled' where id = :o", "invalid obligation status change", o=sc["obligation"])
    # a status can only move along the transition table: offline claims cannot jump to confirmed
    sc2 = await payable("dbg2")
    off = (await H.start_offline(sc2)).json()
    await db_error("update ams_sap_payments set status = 'confirmed' where id = :p", "invalid payment status change", p=off["id"])
    await db_error("update ams_sap_payments set status = 'gateway_verified' where id = :p", "invalid payment status change", p=off["id"])
    # one decision per evidence version; acceptance needs the attestation
    assert (await H.call("POST", f"/sap/student/payments/{off['id']}/evidence", sc2["token"], files=H.pdf_file("e"))).status_code == 201
    ev = await H.scalar("select id::text from ams_sap_payment_evidence where payment_id = :p", p=off["id"])
    await db_error("insert into ams_sap_payment_evidence_reviews (evidence_id, decision, reviewed_by, verified_against_records) values (:e, 'accepted', :u, false)", "ck_sap_evidence_attested", e=ev, u=str(H.U["adm1"]))
    await db_error("insert into ams_sap_payment_evidence_reviews (evidence_id, decision, reviewed_by) values (:e, 'returned', :u)", "ck_sap_evidence_remark", e=ev, u=str(H.U["adm1"]))
    await db_error("update ams_sap_payment_evidence set student_note = 'x' where id = :e", "append-only", e=ev)
    # the obligation cannot become paid without a confirmation, nor be cancelled with a live payment
    await db_error("update ams_sap_fee_obligations set status = 'paid' where id = :o", "payment confirmation", o=sc2["obligation"])
    await db_error("update ams_sap_fee_obligations set status = 'cancelled' where id = :o", "live or confirmed payments", o=sc2["obligation"])


async def t_simulated_payments_are_refused_by_the_database_in_production():
    sc = await payable("prodg")
    async with H.AsyncSessionLocal() as db:
        # The environment the database enforces is its OWN marker (ams_sap_environment), not a session-settable value: a session that sets
        # `sap.environment = development` cannot make a production database accept a simulated payment. Flip the marker inside a transaction
        # that is rolled back (explicit operator flag), try the insert, and always roll back.
        await db.execute(H.text("select set_config('sap.allow_env_change', 'on', true)"))
        await db.execute(H.text("update ams_sap_environment set value = 'production'"))
        await db.execute(H.text("select set_config('sap.allow_env_change', 'off', true)"))
        await db.execute(H.text("select set_config('sap.environment', 'development', false)"))    # the OLD session-settable value is now irrelevant
        try:
            await db.execute(H.text("""insert into ams_sap_payments (obligation_id, student_id, method, status, gateway_code, is_simulated, merchant_order_ref, idempotency_key, amount)
                select id, student_id, 'online', 'created', 'simulator', true, 'SIM-prodtest', 'prodkey-123456', total_amount from ams_sap_fee_obligations where id = :o"""), {"o": sc["obligation"]})
            await db.flush()
        except (IntegrityError, DBAPIError) as e:
            assert "not allowed in production" in str(e.orig), str(e)[:300]
        else:
            raise AssertionError("a simulated payment was accepted in production mode")
        finally:
            await db.rollback()
    assert await H.scalar("select value from ams_sap_environment") in ("development", "test"), "the marker is untouched after the rolled-back transaction"
    # the marker itself cannot be changed without the explicit operator flag
    await db_error("update ams_sap_environment set value = 'production'", "environment marker")
    # the same insert is accepted in development, and is_simulated cannot disagree with the gateway
    await db_error("""insert into ams_sap_payments (obligation_id, student_id, method, status, gateway_code, is_simulated, merchant_order_ref, idempotency_key, amount)
        select id, student_id, 'online', 'created', 'simulator', false, 'SIM-flag', 'flagkey-123456', total_amount from ams_sap_fee_obligations where id = :o""", "ck_sap_payment_simulated_flag", o=sc["obligation"])
    await db_error("""insert into ams_sap_payments (obligation_id, student_id, method, status, gateway_code, is_simulated, merchant_order_ref, idempotency_key, amount)
        select id, student_id, 'online', 'created', 'billdesk', true, 'SAP-flag', 'flagkey-223456', total_amount from ams_sap_fee_obligations where id = :o""", "ck_sap_payment_simulated_flag", o=sc["obligation"])


async def t_payment_access_control():
    sc = await payable("pac")
    other = await H.add_student(sc, "pac2")
    url = f"/sap/student/obligations/{sc['obligation']}/payments/online"
    k = {"Idempotency-Key": uuid.uuid4().hex}
    assert (await H.call("POST", url, other["token"], headers=k)).status_code == 404, "another student's obligation"
    assert (await H.call("POST", url, sc["admin"], headers=k)).status_code == 403
    assert (await H.call("POST", url, None, headers=k)).status_code in (401, 403)
    assert (await H.call("POST", f"/sap/student/obligations/{uuid.uuid4()}/payments/online", sc["token"], headers=k)).status_code == 404
    unpaid = await H.scenario("pac3")
    await H.apply(unpaid)
    assert (await H.call("GET", f"/sap/student/admissions/{unpaid['admission']}", unpaid["token"])).json()["obligation"] is None, "no obligation before clearance approval"


TESTS = [
    ("online: initiation, idempotency (incl. concurrent), single open payment", t_online_initiation_idempotency_and_single_open_payment),
    ("online: gateway success only reaches gateway_verified (nothing paid)", t_gateway_success_only_reaches_gateway_verified),
    ("callbacks: authentication, tampering, size, unknown order, gateway mismatch", t_callback_authentication_and_rejections),
    ("callbacks: duplicate and concurrent deliveries apply once", t_duplicate_and_concurrent_callbacks_apply_once),
    ("pending / failed / cancelled / retry; all attempts retained", t_failed_pending_cancelled_and_retry_keep_history),
    ("amount mismatch, out-of-order and late events -> review", t_amount_mismatch_and_out_of_order_events),
    ("missing callback recovered by status query; browser return never decides", t_missing_callback_and_browser_return_never_decide),
    ("online payment needs explicit administrator confirmation", t_online_payment_needs_administrator_confirmation),
    ("concurrent administrator confirmations have one effect", t_concurrent_confirmations_have_one_effect),
    ("dev simulator endpoint: outcomes, duplicates, bad signature, isolation", t_dev_simulator_endpoint_and_isolation),
    ("offline: receipt is not payment; return / resubmit / verify-and-confirm in one action", t_offline_receipt_alone_is_not_payment_and_return_resubmit_flow),
    ("offline: reject, cancel rules, cross-student isolation", t_offline_reject_cancel_and_isolation),
    ("database payment guards (immutability, transitions, confirmation integrity)", t_database_payment_guards),
    ("simulated payments refused by the database in production mode", t_simulated_payments_are_refused_by_the_database_in_production),
    ("payment access control", t_payment_access_control),
]

if __name__ == "__main__":
    entry("SAP payments", TESTS)
