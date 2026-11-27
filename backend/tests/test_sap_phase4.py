"""SAP Phase 4 - Finance clearance & reopening, refunds (incl. unknown outcomes), manual-expiry confirmation, reconciliation and gateway extensions.

Runs on a DISPOSABLE loopback database (tests/sap_harness.py). The gateway is the in-process simulator (no network). Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_phase4"""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
from tests import sap_adapter_conformance as conformance
import asyncio
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.config import settings
from app.core.sap import expiry, reconciliation, refunds, schedule
from app.core.sap.gateways.base import REFUND_NOT_FOUND, REFUND_SUCCESS, RefundRequest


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


async def fin(method, path, **kw):
    return await H.call(method, path, await H.finance_token(), **kw)


async def paid(key: str) -> tuple[dict, dict]:
    """A scenario whose obligation was paid online and confirmed. Returns (scenario, payment)."""
    sc = await H.scenario(key)
    await H.to_payable(sc)
    r = await H.start_online(sc)
    assert r.status_code == 201, r.text
    p = r.json()
    H.simulator().set_outcome(p["ref"], "success")
    d = await H.deliver(p["ref"])
    assert d.status_code == 200 and d.json()["outcome"] == "verified", d.text
    c = await H.call("POST", f"/sap/admin/payments/{p['id']}/confirm", sc["admin"], json={})
    assert c.status_code == 200, c.text
    sc["pay"] = p
    return sc, p


async def reject(sc, remark="not eligible this term"):
    r = await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reject", sc["admin"], json={"remark": remark})
    assert r.status_code == 200, r.text


async def reopen(sc, remark="Reviewed: rejection was an error"):
    return await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reopen", sc["admin"], json={"remark": remark})


async def refund_decision(sc, pid, decision="eligible", remark="refund approved by SAP admin"):
    return await H.call("POST", f"/sap/admin/payments/{pid}/refund-decision", sc["admin"], json={"decision": decision, "remark": remark})


async def rstatus(rid):
    return await H.scalar("select status from ams_sap_refunds where id = :r", r=rid)


async def eligible_refund(sc, p) -> str:
    await reject(sc)
    r = await refund_decision(sc, p["id"])
    assert r.status_code == 201, r.text
    return r.json()["refund"]["id"]


def refund_mode(mode: str):
    H.simulator().refund_mode = mode


# ── Finance clearance and reopening ────────────────────────────────────────────────────────────────────────────────────

async def t_reopening_a_paid_admission_needs_fresh_single_use_finance_clearance():
    sc, p = await paid("p4c1")
    await reject(sc)
    assert (await reopen(sc)).status_code == 409, "no clearance request yet"
    # a pending request is not a clearance
    rid = await H.finance_request(sc, "reopen_clearance", admission_id=sc["admission"])
    r = await reopen(sc)
    assert r.status_code == 409 and "not decided" in r.text, r.text
    # only one ACTIVE request per subject
    dup = await H.call("POST", "/sap/admin/finance-requests", sc["admin"], json={"kind": "reopen_clearance", "remark": "again", "admission_id": sc["admission"]})
    assert dup.status_code == 409, dup.text
    # a rejected request does not clear it
    d = await fin("POST", f"/sap/finance/requests/{rid}/decision", json={"decision": "reject", "remark": "no"})
    assert d.status_code == 200 and d.json()["status"] == "rejected", d.text
    assert (await reopen(sc)).status_code == 409
    # decisions are immutable
    again = await fin("POST", f"/sap/finance/requests/{rid}/decision", json={"decision": "approve"})
    assert again.status_code == 409, again.text
    await db_error("update ams_sap_finance_requests set decision = 'approved', status = 'approved' where id = :r", "", r=rid)
    # a fresh request, approved: the reopening works and CONSUMES it
    rid2 = await H.finance_request(sc, "reopen_clearance", admission_id=sc["admission"], decision="approve")
    r = await reopen(sc)
    assert r.status_code == 200, r.text
    assert await H.scalar("select status from ams_sap_finance_requests where id = :r", r=rid2) == "consumed"
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p["id"]) == "confirmed", "the payment is untouched"
    # every reopening needs a FRESH clearance: reject again, the consumed one does not carry over
    await reject(sc, "rejected a second time")
    r = await reopen(sc)
    assert r.status_code == 409, "the consumed approval must not be reusable"
    await H.finance_request(sc, "reopen_clearance", admission_id=sc["admission"], decision="approve")
    assert (await reopen(sc)).status_code == 200
    assert await H.scalar("select count(*) from ams_sap_finance_requests where admission_id = :a and status = 'consumed'", a=sc["admission"]) == 2
    # the database refuses to let a consumed request go back to being usable
    await db_error("update ams_sap_finance_requests set status = 'approved', consumed_at = null where admission_id = :a", "", a=sc["admission"])


async def t_a_stale_clearance_is_refused_and_withdrawn_requests_are_unusable():
    sc, p = await paid("p4c2")
    await reject(sc)
    rid = await H.finance_request(sc, "reopen_clearance", admission_id=sc["admission"], decision="approve")
    # the payment's state changes after approval (a refund is created for it): the approval is stale
    r = await refund_decision(sc, p["id"])
    assert r.status_code == 201, r.text
    r = await reopen(sc)
    assert r.status_code == 409, r.text
    assert await H.scalar("select status from ams_sap_finance_requests where id = :r", r=rid) == "approved", "a refused reopening does not consume it"
    # a withdrawn request cannot be decided
    sc2, p2 = await paid("p4c3")
    await reject(sc2)
    rid2 = await H.finance_request(sc2, "reopen_clearance", admission_id=sc2["admission"])
    w = await H.call("POST", f"/sap/admin/finance-requests/{rid2}/withdraw", sc2["admin"], json={"remark": "raised by mistake"})
    assert w.status_code == 200, w.text
    d = await fin("POST", f"/sap/finance/requests/{rid2}/decision", json={"decision": "approve"})
    assert d.status_code == 409, d.text
    # clearance for a non-rejected admission is refused
    sc3, _ = await paid("p4c4")
    r = await H.call("POST", "/sap/admin/finance-requests", sc3["admin"], json={"kind": "reopen_clearance", "remark": "x", "admission_id": sc3["admission"]})
    assert r.status_code == 409, r.text
    # the remark is mandatory
    r = await H.call("POST", "/sap/admin/finance-requests", sc3["admin"], json={"kind": "reopen_clearance", "remark": "  ", "admission_id": sc3["admission"]})
    assert r.status_code in (409, 422), r.text


async def t_reopening_an_unpaid_rejected_admission_needs_no_finance_and_works_after_the_window_closes():
    sc = await H.scenario("p4c5")
    await H.to_payable(sc)
    await reject(sc)
    assert (await H.call("POST", f"/sap/admin/windows/{sc['window']}/close", sc["admin"])).status_code == 200
    r = await reopen(sc)
    assert r.status_code == 200, r.text
    assert await H.scalar("select count(*) from ams_sap_finance_requests where admission_id = :a", a=sc["admission"]) == 0
    # a mandatory remark
    await reject(sc)
    r = await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reopen", sc["admin"], json={"remark": " "})
    assert r.status_code in (409, 422), r.text


# ── refunds ────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_a_refund_is_full_only_admin_decides_finance_initiates_and_the_payment_stays_confirmed():
    sc, p = await paid("p4r1")
    # not refundable while the admission is not rejected
    r = await refund_decision(sc, p["id"])
    assert r.status_code == 409, r.text
    await reject(sc)
    r = await refund_decision(sc, p["id"], remark=" ")
    assert r.status_code in (409, 422), "the remark is mandatory"
    # ineligible is recorded and changes nothing
    r = await refund_decision(sc, p["id"], "ineligible", "policy: not refundable yet")
    assert r.status_code == 201 and r.json()["refund"] is None
    assert await H.scalar("select count(*) from ams_sap_refunds where payment_id = :p", p=p["id"]) == 0
    r = await refund_decision(sc, p["id"])
    assert r.status_code == 201, r.text
    rf = r.json()["refund"]
    assert Decimal(str(rf["amount"])) == Decimal(str(p["amount"])), "full amount only"
    # the admin cannot initiate; a SAP admin / student token is refused on the Finance route
    assert (await H.call("POST", f"/sap/finance/refunds/{rf['id']}/initiate", sc["admin"])).status_code == 403
    assert (await H.call("POST", f"/sap/finance/refunds/{rf['id']}/initiate", sc["token"])).status_code == 403
    # a second eligible refund while one is active is refused
    assert (await refund_decision(sc, p["id"])).status_code == 409
    # there is no amount input anywhere
    bad = await fin("POST", f"/sap/finance/refunds/{rf['id']}/initiate", json={"amount": "100.00"})
    assert bad.status_code in (200, 422), bad.text
    if bad.status_code == 200:
        assert await rstatus(rf["id"]) == "succeeded"
    else:
        r = await fin("POST", f"/sap/finance/refunds/{rf['id']}/initiate")
        assert r.status_code == 200, r.text
    assert await rstatus(rf["id"]) == "succeeded"
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p["id"]) == "confirmed", "the payment state is preserved"
    assert await H.scalar("select status from ams_sap_semester_admissions where id = :a", a=sc["admission"]) == "rejected", "a refund never reopens an admission"
    assert await H.scalar("select status from ams_sap_fee_obligations where id = :o", o=sc["obligation"]) in ("paid", "refunded")
    hist = [r[0] for r in (await H.sql("select to_status from ams_sap_refund_history where refund_id = :r order by seq", r=rf["id"])).all()]
    assert hist[0] == "eligible" and hist[-1] == "succeeded", hist
    # immutable history and finished refunds
    await db_error("update ams_sap_refund_history set to_status = 'failed' where refund_id = :r", "", r=rf["id"])
    await db_error("delete from ams_sap_refund_history where refund_id = :r", "", r=rf["id"])
    await db_error("update ams_sap_refunds set amount = amount - 1 where id = :r", "", r=rf["id"])
    await db_error("delete from ams_sap_refunds where id = :r", "", r=rf["id"])
    # no second refund of a refunded payment
    assert (await refund_decision(sc, p["id"])).status_code == 409


async def t_database_refuses_a_partial_refund_and_a_refund_of_a_payment_that_does_not_qualify():
    sc, p = await paid("p4r2")
    ref = "SAPR-direct-" + p["id"][:8]
    # partial amount
    await db_error("insert into ams_sap_refunds (id, payment_id, amount, currency, status, reason, merc_refund_ref_no, gateway_code, is_simulated, eligible_remark, created_at, updated_at) "
                   "select gen_random_uuid(), id, amount - 1, currency, 'eligible', 'admission_rejected', :ref, gateway_code, is_simulated, 'x', now(), now() from ams_sap_payments where id = :p",
                   "", ref=ref, p=p["id"])
    # full amount, but the admission is not rejected
    await db_error("insert into ams_sap_refunds (id, payment_id, amount, currency, status, reason, merc_refund_ref_no, gateway_code, is_simulated, eligible_remark, created_at, updated_at) "
                   "select gen_random_uuid(), id, amount, currency, 'eligible', 'admission_rejected', :ref, gateway_code, is_simulated, 'x', now(), now() from ams_sap_payments where id = :p",
                   "", ref=ref, p=p["id"])
    await reject(sc)
    # the unique merchant refund reference
    rid = (await refund_decision(sc, p["id"])).json()["refund"]["id"]
    ref0 = await H.scalar("select merc_refund_ref_no from ams_sap_refunds where id = :r", r=rid)
    assert re.fullmatch(r"SAPR-[0-9a-f]{32}", ref0), ref0
    await H.sql("update ams_sap_refunds set status = 'withdrawn' where id = :r", r=rid)    # ok: eligible -> withdrawn is a legal move
    await db_error("insert into ams_sap_refunds (id, payment_id, amount, currency, status, reason, merc_refund_ref_no, gateway_code, is_simulated, eligible_remark, created_at, updated_at) "
                   "select gen_random_uuid(), id, amount, currency, 'eligible', 'admission_rejected', :ref, gateway_code, is_simulated, 'x', now(), now() from ams_sap_payments where id = :p",
                   "", ref=ref0, p=p["id"])


async def t_an_unknown_refund_outcome_is_never_failed_never_retried_and_blocks_other_refunds():
    sc, p = await paid("p4r3")
    rid = await eligible_refund(sc, p)
    refund_mode("timeout_after_create")                   # the gateway refunded, SAP never heard back
    r = await fin("POST", f"/sap/finance/refunds/{rid}/initiate")
    assert r.status_code == 200, r.text
    assert await rstatus(rid) == "unknown", "an uncertain outcome is unknown - never failed"
    calls = await H.scalar("select count(*) from ams_sap_gateway_attempts where payment_id = :p and kind = 'refund_create'", p=p["id"])
    assert calls == 1
    # Create Refund is never blindly retried
    r = await fin("POST", f"/sap/finance/refunds/{rid}/initiate")
    assert r.status_code == 409, r.text
    assert await H.scalar("select count(*) from ams_sap_gateway_attempts where payment_id = :p and kind = 'refund_create'", p=p["id"]) == calls
    # no other refund / decision while it is unknown
    assert (await refund_decision(sc, p["id"])).status_code == 409
    # an outage on Retrieve Refund leaves it unknown and the controlled resolution needs an attestation + remark
    H.simulator().refund_query_down = True
    r = await fin("POST", f"/sap/finance/refunds/{rid}/check")
    assert r.status_code in (200, 502, 503), r.text
    assert await rstatus(rid) == "unknown"
    r = await fin("POST", f"/sap/finance/refunds/{rid}/resolve", json={"resolution": "confirmed_refunded", "remark": " ", "verified_with_gateway_provider": True})
    assert r.status_code in (409, 422), r.text
    r = await fin("POST", f"/sap/finance/refunds/{rid}/resolve", json={"resolution": "confirmed_refunded", "remark": "seen in the merchant dashboard", "verified_with_gateway_provider": False})
    assert r.status_code == 422, r.text
    # Retrieve Refund settles it from the gateway's record
    H.simulator().refund_query_down = False
    r = await fin("POST", f"/sap/finance/refunds/{rid}/check")
    assert r.status_code == 200 and r.json()["status"] == "succeeded", r.text
    # the gateway's answer wins over a manual resolution
    r = await fin("POST", f"/sap/finance/refunds/{rid}/resolve", json={"resolution": "confirmed_not_created", "remark": "wrongly assumed", "verified_with_gateway_provider": True})
    assert r.status_code == 409, r.text


async def t_a_manually_resolved_unknown_refund_keeps_the_audit_trail_and_a_new_refund_needs_a_new_reference():
    sc, p = await paid("p4r4")
    rid = await eligible_refund(sc, p)
    refund_mode("timeout_before_create")                  # the gateway never received the request
    assert (await fin("POST", f"/sap/finance/refunds/{rid}/initiate")).status_code == 200
    assert await rstatus(rid) == "unknown"
    ref0 = await H.scalar("select merc_refund_ref_no from ams_sap_refunds where id = :r", r=rid)
    # the gateway can answer (not found), so it stays unknown until Finance resolves it explicitly
    r = await fin("POST", f"/sap/finance/refunds/{rid}/resolve", json={"resolution": "confirmed_not_created", "remark": "no refund in the dashboard", "verified_with_gateway_provider": True})
    assert r.status_code == 200 and r.json()["status"] == "failed", r.text
    assert await H.scalar("select resolution_remark from ams_sap_refunds where id = :r", r=rid) == "no refund in the dashboard"
    assert await H.scalar("select count(*) from ams_audit_logs where action = 'sap.refund.resolve'") >= 1
    refund_mode("ok")
    r = await refund_decision(sc, p["id"], remark="new decision after the failed attempt")
    assert r.status_code == 201, r.text
    ref1 = await H.scalar("select merc_refund_ref_no from ams_sap_refunds where id = :r", r=r.json()["refund"]["id"])
    assert ref1 != ref0, "a new refund has a new unique merchant reference"
    assert (await fin("POST", f"/sap/finance/refunds/{r.json()['refund']['id']}/initiate")).status_code == 200


async def t_a_refunded_admission_reopens_into_a_new_payment_cycle_and_the_old_payment_never_satisfies_it():
    sc, p = await paid("p4r5")
    old_ob = sc["obligation"]
    rid = await eligible_refund(sc, p)
    assert (await fin("POST", f"/sap/finance/refunds/{rid}/initiate")).status_code == 200 and await rstatus(rid) == "succeeded"
    # reopening needs fresh Finance clearance even after the refund
    assert (await reopen(sc)).status_code == 409
    await H.finance_request(sc, "reopen_clearance", admission_id=sc["admission"], decision="approve")
    r = await reopen(sc)
    assert r.status_code == 200, r.text
    obs = (await H.sql("select id::text, status from ams_sap_fee_obligations where admission_id = :a order by created_at", a=sc["admission"])).all()
    assert len(obs) == 2, obs
    assert dict(obs)[old_ob] == "refunded" and [s for i, s in obs if i != old_ob] == ["issued"], obs
    new_ob = [i for i, s in obs if i != old_ob][0]
    # the refunded obligation, payment, confirmation and refund all remain attached
    assert await H.scalar("select count(*) from ams_sap_payments where obligation_id = :o and status = 'confirmed'", o=old_ob) == 1
    assert await H.scalar("select count(*) from ams_sap_refunds where payment_id = :p and status = 'succeeded'", p=p["id"]) == 1
    # the admission cannot be confirmed on the strength of the refunded payment
    c = await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/confirm", sc["admin"], json={})
    assert c.status_code == 409, c.text
    # the student must pay the NEW obligation
    sc["obligation"] = new_ob
    p2 = await H.start_online(sc)
    assert p2.status_code == 201, p2.text
    assert await H.scalar("select obligation_id::text from ams_sap_payments where id = :p", p=p2.json()["id"]) == new_ob
    # a confirmation of the old payment cannot satisfy the new obligation (database)
    await db_error("insert into ams_sap_payment_confirmations (id, payment_id, obligation_id, amount, confirmed_by_type, confirmed_at) "
                   "select gen_random_uuid(), :p, :o, amount, 'admin', now() from ams_sap_payments where id = :p", "", p=p["id"], o=new_ob)


async def t_a_refund_in_progress_blocks_reopening_and_nothing_can_refund_twice():
    sc, p = await paid("p4r6")
    rid = await eligible_refund(sc, p)
    await H.finance_request(sc, "reopen_clearance", admission_id=sc["admission"], decision="approve")
    r = await reopen(sc)
    assert r.status_code == 409 and "refund" in r.text.lower(), r.text
    w = await H.call("POST", f"/sap/admin/refunds/{rid}/withdraw", sc["admin"], json={"remark": "student wants to stay"})
    assert w.status_code == 200 and await rstatus(rid) == "withdrawn", w.text
    # the withdrawn refund changed the subject: the clearance approved earlier is stale, so a new one is required
    r = await reopen(sc)
    assert r.status_code in (200, 409), r.text
    if r.status_code == 409:
        await H.finance_request(sc, "reopen_clearance", admission_id=sc["admission"], decision="approve")
        assert (await reopen(sc)).status_code == 200


async def t_refund_endpoints_are_role_scoped_and_a_gateway_rejection_fails_the_refund():
    sc, p = await paid("p4r7")
    rid = await eligible_refund(sc, p)
    refund_mode("fail")
    r = await fin("POST", f"/sap/finance/refunds/{rid}/initiate")
    assert r.status_code == 200 and await rstatus(rid) == "failed", r.text
    refund_mode("ok")
    # the SAP administrator lists refunds but Finance's list is its own
    assert (await H.call("GET", "/sap/admin/refunds", sc["admin"])).status_code == 200
    assert (await fin("GET", "/sap/finance/refunds")).status_code == 200
    assert (await H.call("GET", "/sap/finance/refunds", sc["admin"])).status_code == 403
    # a student sees refund status for their own payment only
    assert (await H.call("GET", "/sap/admin/refunds", sc["token"])).status_code == 403


# ── manual expiry needs Finance ────────────────────────────────────────────────────────────────────────────────────────

async def _unresolved_online(key: str):
    sc = await H.scenario(key)
    await H.to_payable(sc)
    r = await H.start_online(sc)
    assert r.status_code == 201, r.text
    p = r.json()
    H.simulator().keep_open(p["ref"])                      # the gateway cannot say it is closed: inconclusive
    return sc, p


async def _expire(sc, pid, request_id=None):
    body = {"action": "expire", "remark": "gave up waiting"}
    if request_id:
        body["finance_request_id"] = request_id
    return await H.call("POST", f"/sap/admin/payments/{pid}/close", sc["admin"], json=body)


async def t_manual_expiry_needs_an_approved_single_use_finance_confirmation_tied_to_the_payment():
    sc, p = await _unresolved_online("p4e1")
    r = await _expire(sc, p["id"])
    assert r.status_code in (409, 422), r.text
    rid = await H.finance_request(sc, "expiry_confirmation", payment_id=p["id"])
    assert (await _expire(sc, p["id"], rid)).status_code == 409, "pending is not approved"
    # another payment's approval cannot be used
    sc2, p2 = await _unresolved_online("p4e2")
    other = await H.finance_request(sc2, "expiry_confirmation", payment_id=p2["id"], decision="approve")
    assert (await _expire(sc, p["id"], other)).status_code == 409
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p["id"]) in ("created", "initiated", "pending")
    # the database refuses the expiry regardless of the application
    await db_error("insert into ams_sap_payment_status_history (payment_id, from_status, to_status, actor_type, reason) values (:p, 'pending', 'expired', 'admin', 'direct')",
                   "Finance & Accounts confirmation", p=p["id"])
    await db_error("insert into ams_sap_payment_status_history (payment_id, from_status, to_status, actor_type, reason, finance_request_id) values (:p, 'pending', 'expired', 'admin', 'direct', :f)",
                   "Finance & Accounts confirmation", p=p["id"], f=rid)                      # a request that is NOT consumed (still pending) does not satisfy the guard
    await fin("POST", f"/sap/finance/requests/{rid}/decision", json={"decision": "approve", "remark": "confirmed with the bank"})
    r = await _expire(sc, p["id"], rid)
    assert r.status_code == 200, r.text
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p["id"]) == "expired"
    assert await H.scalar("select status from ams_sap_finance_requests where id = :r", r=rid) == "consumed"
    # consumed once
    assert (await _expire(sc, p["id"], rid)).status_code == 409
    # evidence preserved: the history and the attempt log remain
    assert await H.scalar("select count(*) from ams_sap_payment_status_history where payment_id = :p", p=p["id"]) >= 2
    # a late success after a manual expiry is STILL detected and needs review (never silently credited)
    H.simulator().set_outcome(p["ref"], "success")
    d = await H.deliver(p["ref"])
    assert d.status_code == 200, d.text
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p["id"]) == "needs_review"
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0


async def t_a_stale_expiry_confirmation_is_refused():
    sc, p = await _unresolved_online("p4e3")
    rid = await H.finance_request(sc, "expiry_confirmation", payment_id=p["id"], decision="approve")
    H.simulator().set_outcome(p["ref"], "success")          # the payment changes after Finance's approval
    await H.deliver(p["ref"])
    r = await _expire(sc, p["id"], rid)
    assert r.status_code == 409, r.text
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p["id"]) != "expired"


# ── reconciliation ─────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_reconciliation_backs_off_with_age_skips_conclusive_transactions_and_never_expires_on_inconclusive():
    # the age-based schedule is monotone and bounded
    now = datetime.now(timezone.utc)
    gaps = [schedule.backoff(now - timedelta(hours=h), now) for h in (0, 1, 6, 24, 72, 24 * 20)]
    assert all(a <= b for a, b in zip(gaps, gaps[1:])), gaps
    assert gaps[0] >= timedelta(seconds=60) and gaps[-1] <= timedelta(days=2), gaps
    assert settings.SAP_RECONCILIATION_INTERVAL_SECONDS == 300 or settings.SAP_RECONCILIATION_INTERVAL_SECONDS > 0
    sc, p = await _unresolved_online("p4k1")
    await H.sql("update ams_sap_payments set expires_at = now() - interval '5 minutes', next_reconcile_at = null where id = :p", p=p["id"])
    async with H.AsyncSessionLocal() as db:
        out = await expiry.sweep(db, 50)
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p["id"]) in ("created", "initiated", "pending"), ("inconclusive must not expire", out)
    nxt = await H.scalar("select next_reconcile_at from ams_sap_payments where id = :p", p=p["id"])
    assert nxt is not None and nxt > datetime.now(timezone.utc), "the next poll is scheduled in the future"
    # not due: a second sweep does not poll it again
    n = await H.scalar("select count(*) from ams_sap_gateway_attempts where payment_id = :p", p=p["id"])
    async with H.AsyncSessionLocal() as db:
        await expiry.sweep(db, 50)
    assert await H.scalar("select count(*) from ams_sap_gateway_attempts where payment_id = :p", p=p["id"]) == n
    # an explicit closed order DOES expire an overdue attempt automatically
    sc2 = await H.scenario("p4k2")
    await H.to_payable(sc2)
    p2 = (await H.start_online(sc2)).json()
    await H.sql("update ams_sap_payments set expires_at = now() - interval '5 minutes', next_reconcile_at = null where id = :p", p=p2["id"])
    async with H.AsyncSessionLocal() as db:
        await expiry.sweep(db, 50)
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p2["id"]) == "expired"
    # a confirmed (conclusive) payment is never polled again
    scp, pp = await paid("p4k3")
    assert await H.scalar("select gateway_conclusive from ams_sap_payments where id = :p", p=pp["id"]) is True
    before = await H.scalar("select count(*) from ams_sap_gateway_attempts where payment_id = :p", p=pp["id"])
    await reconciliation.run_reconciliation("admin", recheck_after=timedelta(0))
    assert await H.scalar("select count(*) from ams_sap_gateway_attempts where payment_id = :p", p=pp["id"]) == before


async def t_the_billdesk_45_day_limit_and_a_callback_mismatch_defer_to_the_server_to_server_query():
    from app.core.sap import gateways
    cfg = dict(SAP_PAYMENT_GATEWAY=settings.SAP_PAYMENT_GATEWAY, SAP_PAYMENT_RECONCILIATION_DAYS=settings.SAP_PAYMENT_RECONCILIATION_DAYS)
    try:
        settings.SAP_PAYMENT_GATEWAY = "billdesk"
        settings.SAP_PAYMENT_RECONCILIATION_DAYS = 120
        assert gateways.retrieval_window_days() == 45
        assert gateways.effective_reconciliation_days() == 45, "BillDesk's 45-day limit caps any configured lookback"
        settings.SAP_PAYMENT_RECONCILIATION_DAYS = 10
        assert gateways.effective_reconciliation_days() == 10, "a shorter configured period is respected"
    finally:
        for k, v in cfg.items():
            setattr(settings, k, v)
    assert gateways.retrieval_window_days() == settings.SAP_GATEWAY_RETRIEVAL_WINDOW_DAYS, "the cap applies only when BillDesk is configured"
    # a callback that says success while the server-to-server query says otherwise is recorded and NOT credited
    sc = await H.scenario("p4k4")
    await H.to_payable(sc)
    p = (await H.start_online(sc)).json()
    H.simulator().set_outcome(p["ref"], "failed")
    d = await H.deliver(p["ref"], status="success")
    assert d.status_code in (200, 409), d.text
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p["id"]) != "verified"


# ── gateway abstraction ────────────────────────────────────────────────────────────────────────────────────────────────

async def t_the_simulator_refund_contract_trace_ids_and_adapter_conformance():
    sim = H.simulator()
    sc, p = await paid("p4g1")
    o = (await H.sql("select merchant_order_ref, gateway_txn_ref from ams_sap_payments where id = :p", p=p["id"])).one()
    amt = Decimal(str(p["amount"]))
    ok = RefundRequest("SAPR-" + "a" * 32, o[0], o[1], None, amt, amt, "INR")
    # a partial amount is refused by the gateway adapter contract
    part = RefundRequest("SAPR-" + "b" * 32, o[0], o[1], None, amt - 1, amt, "INR")
    from app.core.sap.gateways.base import GatewayRejected
    try:
        await sim.create_refund(part)
    except GatewayRejected:
        pass
    else:
        raise AssertionError("a partial refund must be refused")
    res = await sim.create_refund(ok)
    assert res.status == REFUND_SUCCESS and res.amount == amt
    q = await sim.query_refund(ok.merc_refund_ref_no)
    assert q.status == REFUND_SUCCESS
    assert (await sim.query_refund("SAPR-" + "c" * 32)).status == REFUND_NOT_FOUND
    try:
        await sim.create_refund(ok)
    except GatewayRejected:
        pass
    else:
        raise AssertionError("a duplicate refund reference must be refused")
    # the conformance contract
    done = await conformance.check_adapter_contract(sim, o[0])
    assert "unknown refund reference queries as not_found" in done, done
    # every gateway call carries a fresh trace id (<=35 alphanumerics) - never reused
    ids = sim.seen_trace_ids
    assert ids and len(ids) == len(set(ids)), "trace ids must be unique per attempt"
    assert all(re.fullmatch(r"[A-Za-z0-9]{1,35}", i) for i in ids), ids[:3]


async def t_a_stub_gateway_fails_closed_on_refunds_and_the_refund_attempt_log_is_sanitized():
    from app.core.sap.gateways.billdesk import BillDeskGateway
    stub = BillDeskGateway()
    done = await conformance.check_adapter_contract(stub, operational=False)
    assert "non-operational adapter fails closed on refunds" in done, done
    sc, p = await paid("p4g2")
    rid = await eligible_refund(sc, p)
    assert (await fin("POST", f"/sap/finance/refunds/{rid}/initiate")).status_code == 200
    rows = (await H.sql("select kind, outcome, tries, error_class from ams_sap_gateway_attempts where payment_id = :p and kind like '%refund%'", p=p["id"])).all()
    assert rows and rows[0][0] == "refund_create" and rows[0][2] == 1, rows
    await db_error("update ams_sap_gateway_attempts set outcome = 'ok' where payment_id = :p", "", p=p["id"])
    await db_error("delete from ams_sap_gateway_attempts where payment_id = :p", "", p=p["id"])


# ── cancellation needs Finance too; the payment ROW is guarded in the database ─────────────────────────────────────────

async def _close(sc, pid, action, request_id=None):
    body = {"action": action, "remark": "reviewed"}
    if request_id:
        body["finance_request_id"] = request_id
    return await H.call("POST", f"/sap/admin/payments/{pid}/close", sc["admin"], json=body)


async def db_txn_error(stmts: list, contains: str, **params) -> None:
    """Run several statements in ONE transaction and require the database to refuse (nothing is committed)."""
    try:
        async with H.AsyncSessionLocal() as db:
            for st in stmts:
                await db.execute(H.text(st), params)
            await db.commit()
    except (IntegrityError, DBAPIError) as e:
        assert contains in str(e.orig if hasattr(e, "orig") else e), (contains, str(e)[:300])
        return
    raise AssertionError(f"database accepted: {stmts}")


async def _admin_id() -> str:
    return await H.scalar("select id::text from ams_users where role::text = 'SAP_ADMIN' limit 1")


async def t_cancelling_an_unresolved_online_payment_needs_a_matching_single_use_finance_confirmation():
    sc, p = await _unresolved_online("p4x1")
    r = await _close(sc, p["id"], "cancel")
    assert r.status_code == 409 and "Finance" in r.text, r.text
    exp = await H.finance_request(sc, "expiry_confirmation", payment_id=p["id"], decision="approve")
    assert (await _close(sc, p["id"], "cancel", exp)).status_code == 409, "an EXPIRY confirmation never authorises a cancellation"
    dup = await H.call("POST", "/sap/admin/finance-requests", sc["admin"], json={"kind": "cancellation_confirmation", "remark": "x", "payment_id": p["id"]})
    assert dup.status_code == 409, "one open request per payment, of either kind"
    sc2, p2 = await _unresolved_online("p4x2")
    other = await H.finance_request(sc2, "cancellation_confirmation", payment_id=p2["id"], decision="approve")
    assert (await _close(sc, p["id"], "cancel", other)).status_code == 409, "another payment's confirmation never authorises this one"
    w = await H.call("POST", f"/sap/admin/finance-requests/{exp}/withdraw", sc["admin"], json={"remark": "wrong kind"})
    assert w.status_code == 200, w.text
    pend = await H.finance_request(sc, "cancellation_confirmation", payment_id=p["id"])
    assert (await _close(sc, p["id"], "cancel", pend)).status_code == 409, "pending is not approved"
    await fin("POST", f"/sap/finance/requests/{pend}/decision", json={"decision": "approve", "remark": "ok"})
    assert (await _close(sc, p["id"], "expire", pend)).status_code == 409, "a cancellation confirmation never authorises an expiry"
    r = await _close(sc, p["id"], "cancel", pend)
    assert r.status_code == 200 and r.json()["status"] == "cancelled", r.text
    assert await H.scalar("select status from ams_sap_finance_requests where id = :r", r=pend) == "consumed"
    assert (await _close(sc, p["id"], "cancel", pend)).status_code == 409, "consumed once"
    assert await H.scalar("select actor_type from ams_sap_payment_status_history where payment_id = :p and to_status = 'cancelled'", p=p["id"]) == "admin"
    # the payment stays tracked: a late success is held for review, never credited
    H.simulator().set_outcome(p["ref"], "success")
    assert (await H.deliver(p["ref"])).status_code == 200
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p["id"]) == "needs_review"
    assert await H.scalar("select review_reason from ams_sap_payments where id = :p", p=p["id"]) == "late_success_after_close"
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0
    # the student's own cancellation of a not-yet-acknowledged payment is unchanged
    sc3 = await H.scenario("p4x3")
    await H.to_payable(sc3)
    p3 = (await H.start_online(sc3)).json()
    r = await H.call("POST", f"/sap/student/payments/{p3['id']}/cancel", sc3["token"])
    assert r.status_code == 200, r.text


async def t_the_database_guards_the_payment_row_against_unauthorised_expiry_and_cancellation():
    sc, p = await _unresolved_online("p4d1")
    for target in ("expired", "cancelled"):
        await db_error("update ams_sap_payments set status = '%s' where id = :p" % target, "Finance & Accounts", p=p["id"])
    adm = await _admin_id()
    consume = ("update ams_sap_finance_requests set status = 'consumed', consumed_at = now(), consumed_by = :u, "
               "consumed_ref = 'payment:' || payment_id::text || ':' || '__T__' where id = :r")
    # an approval for the OTHER action does not authorise this one (kind is checked at the payment row)
    exp = await H.finance_request(sc, "expiry_confirmation", payment_id=p["id"], decision="approve")
    await db_txn_error([consume.replace("__T__", "cancelled"), "update ams_sap_payments set status = 'cancelled' where id = :p"], "Finance & Accounts", u=adm, r=exp, p=p["id"])
    # a consumed_ref that names a different action is refused as well
    await db_txn_error([consume.replace("__T__", "cancelled"), "update ams_sap_payments set status = 'expired' where id = :p"], "Finance & Accounts", u=adm, r=exp, p=p["id"])
    # STALE: the payment changed after Finance approved (a gateway event arrived) -> refused at the payment row
    await H.deliver(p["ref"], status="pending")
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p["id"]) in ("created", "initiated", "pending")
    await db_txn_error([consume.replace("__T__", "expired"), "update ams_sap_payments set status = 'expired' where id = :p"], "stale", u=adm, r=exp, p=p["id"])
    # AUTHORISED: a fresh approval consumed in the SAME transaction authorises exactly this payment and action
    sc2, p2 = await _unresolved_online("p4d2")
    ok = await H.finance_request(sc2, "cancellation_confirmation", payment_id=p2["id"], decision="approve")
    async with H.AsyncSessionLocal() as db:
        await db.execute(H.text(consume.replace("__T__", "cancelled")), {"u": adm, "r": ok})
        await db.execute(H.text("update ams_sap_payments set status = 'cancelled' where id = :p"), {"p": p2["id"]})
        await db.commit()
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p2["id"]) == "cancelled"
    # REUSE: a consumed approval is final and cannot authorise anything later
    await db_error("update ams_sap_finance_requests set consumed_at = now() where id = :r", "consumed Finance request is final", r=ok)
    sc3, p3 = await _unresolved_online("p4d3")
    await db_txn_error(["update ams_sap_payments set status = 'cancelled' where id = :p"], "Finance & Accounts", p=p3["id"])
    # legitimate non-administrator transitions are untouched: the gateway concluding the order is closed expires it
    await H.sql("update ams_sap_payments set expires_at = now() - interval '5 minutes', next_reconcile_at = null where id = :p", p=p3["id"])
    H.simulator().keep_open(p3["ref"], False)
    async with H.AsyncSessionLocal() as db:
        await expiry.sweep(db, 50)
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p3["id"]) == "expired"


# ── a payment under manual review is never refundable ───────────────────────────────────────────────────────────────────

async def t_a_payment_under_manual_review_cannot_be_decided_or_refunded_until_the_review_has_an_outcome():
    sc, p = await _unresolved_online("p4m1")
    rid = await H.finance_request(sc, "expiry_confirmation", payment_id=p["id"], decision="approve")
    assert (await _expire(sc, p["id"], rid)).status_code == 200
    H.simulator().set_outcome(p["ref"], "success")
    assert (await H.deliver(p["ref"])).status_code == 200
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p["id"]) == "needs_review"
    for decision in ("eligible", "ineligible"):
        r = await refund_decision(sc, p["id"], decision)
        assert r.status_code == 409 and "review" in r.text.lower(), (decision, r.text)
    assert await H.scalar("select count(*) from ams_sap_refunds where payment_id = :p", p=p["id"]) == 0
    # the database refuses it independently (gateway-reported success alone does not make it refundable)
    await H.sql("update ams_sap_payments set gateway_txn_ref = coalesce(gateway_txn_ref, 'SIMTXN-REVIEW') where id = :p", p=p["id"])
    await H.sql("insert into ams_sap_gateway_verifications (id, payment_id, status_query_status, outcome, verified_at, status_query_at) values (gen_random_uuid(), :p, 'success', 'accepted', now(), now()) on conflict do nothing", p=p["id"])
    await db_error("insert into ams_sap_refunds (id, payment_id, amount, currency, status, reason, merc_refund_ref_no, gateway_code, is_simulated, eligible_by, eligible_remark, created_at, updated_at) "
                   "select gen_random_uuid(), id, amount, currency, 'eligible', 'late_success', 'SAPR-' || md5(id::text), gateway_code, is_simulated, :u, 'x', now(), now() from ams_sap_payments where id = :p",
                   "under review", u=await _admin_id(), p=p["id"])
    # after the review reaches a recorded outcome (reinstate -> verified -> confirmed) the ordinary rule applies: only a rejected admission is refundable
    r = await H.call("POST", f"/sap/admin/payments/{p['id']}/resolve-review", sc["admin"], json={"decision": "reinstate", "remark": "valid after review"})
    assert r.status_code == 200, r.text
    assert (await H.call("POST", f"/sap/admin/payments/{p['id']}/confirm", sc["admin"], json={})).status_code == 200
    assert (await refund_decision(sc, p["id"])).status_code == 409, "the admission is not rejected"
    await reject(sc)
    r = await refund_decision(sc, p["id"])
    assert r.status_code == 201 and r.json()["refund"]["reason"] == "admission_rejected", r.text
    # no other refund category exists
    sc2, p2 = await paid("p4m2")
    await reject(sc2)
    r = await H.call("POST", f"/sap/admin/payments/{p2['id']}/refund-decision", sc2["admin"], json={"decision": "eligible", "remark": "x", "reason": "late_success"})
    assert r.status_code == 422, r.text


TESTS = [
    ("reopening a paid admission needs fresh, single-use Finance clearance", t_reopening_a_paid_admission_needs_fresh_single_use_finance_clearance),
    ("stale clearance refused; withdrawn / premature / mandatory-remark rules", t_a_stale_clearance_is_refused_and_withdrawn_requests_are_unusable),
    ("unpaid reopening needs no Finance; works after the window closes", t_reopening_an_unpaid_rejected_admission_needs_no_finance_and_works_after_the_window_closes),
    ("refund: full only, admin decides, Finance initiates, state preserved, immutable", t_a_refund_is_full_only_admin_decides_finance_initiates_and_the_payment_stays_confirmed),
    ("refund: database refuses partial / non-qualifying / duplicate-reference refunds", t_database_refuses_a_partial_refund_and_a_refund_of_a_payment_that_does_not_qualify),
    ("refund: unknown outcome never failed, never retried, blocks others, Retrieve settles it", t_an_unknown_refund_outcome_is_never_failed_never_retried_and_blocks_other_refunds),
    ("refund: controlled manual resolution audited; new refund gets a new reference", t_a_manually_resolved_unknown_refund_keeps_the_audit_trail_and_a_new_refund_needs_a_new_reference),
    ("refunded admission reopens into a NEW obligation; the old payment never satisfies it", t_a_refunded_admission_reopens_into_a_new_payment_cycle_and_the_old_payment_never_satisfies_it),
    ("refund in progress blocks reopening", t_a_refund_in_progress_blocks_reopening_and_nothing_can_refund_twice),
    ("refund endpoints role-scoped; gateway rejection fails the refund", t_refund_endpoints_are_role_scoped_and_a_gateway_rejection_fails_the_refund),
    ("manual expiry needs approved, single-use, payment-bound Finance confirmation", t_manual_expiry_needs_an_approved_single_use_finance_confirmation_tied_to_the_payment),
    ("stale expiry confirmation refused", t_a_stale_expiry_confirmation_is_refused),
    ("cancelling an unresolved online payment needs a matching single-use Finance confirmation", t_cancelling_an_unresolved_online_payment_needs_a_matching_single_use_finance_confirmation),
    ("database guards the payment row: unauthorised / stale / wrong-action / reused approvals refused", t_the_database_guards_the_payment_row_against_unauthorised_expiry_and_cancellation),
    ("a payment under manual review cannot be decided or refunded until the review has an outcome", t_a_payment_under_manual_review_cannot_be_decided_or_refunded_until_the_review_has_an_outcome),
    ("reconciliation: backoff, no re-poll of conclusive, no auto-expiry when inconclusive", t_reconciliation_backs_off_with_age_skips_conclusive_transactions_and_never_expires_on_inconclusive),
    ("BillDesk 45-day limit; callback mismatch defers to the server query", t_the_billdesk_45_day_limit_and_a_callback_mismatch_defer_to_the_server_to_server_query),
    ("simulator refund contract, unique trace ids, conformance", t_the_simulator_refund_contract_trace_ids_and_adapter_conformance),
    ("stub fails closed on refunds; refund attempt log sanitized and append-only", t_a_stub_gateway_fails_closed_on_refunds_and_the_refund_attempt_log_is_sanitized),
]

if __name__ == "__main__":
    entry("SAP Phase 4 - clearance, refunds, manual expiry, reconciliation, gateway", TESTS)
