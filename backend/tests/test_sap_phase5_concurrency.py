"""SAP Phase 5A - concurrency and race-condition verification of the Finance approval, refund, payment-closing and reconciliation workflows.

Runs on a DISPOSABLE loopback database (tests/sap_harness.py). Every request goes through the real ASGI application and the real PostgreSQL row locks:
  * `RowLock` holds `SELECT ... FOR UPDATE` on a row from a SEPARATE database session, so a test can PROVE that a request blocks on the lock (and what it
    did not do while blocked) and that it completes correctly once the lock is released;
  * `Hook` wraps a simulator gateway method so a race window is opened deterministically (for example: the gateway answers, then something else happens
    before the answer is applied);
  * `asyncio.gather` with small offsets runs genuinely interleaved requests (separate pooled connections, separate transactions) repeatedly, and every
    iteration must satisfy the same invariants whichever side wins.
No business rule is changed by these tests. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_phase5_concurrency"""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
from tests import test_sap_phase4 as P4
import asyncio
from datetime import timedelta

from app.core.sap import expiry, reconciliation


# ── techniques ──────────────────────────────────────────────────────────────────────────────────────────────────────────

class RowLock:
    """Holds a row lock (`FOR UPDATE`) in its own session/transaction until the block exits."""

    def __init__(self, table: str, row_id: str):
        self.table, self.row_id, self.db = table, row_id, None

    async def __aenter__(self):
        self.db = H.AsyncSessionLocal()
        await self.db.execute(H.text(f"select id from {self.table} where id = :i for update"), {"i": self.row_id})
        return self

    async def __aexit__(self, *a):
        await self.db.rollback()
        await self.db.close()


class Hook:
    """Temporarily wraps a simulator method: `make(orig)` returns the replacement coroutine function."""

    def __init__(self, name: str, make):
        self.name, self.make = name, make

    def __enter__(self):
        sim = H.simulator()
        setattr(sim, self.name, self.make(getattr(sim, self.name)))
        return self

    def __exit__(self, *a):
        H.simulator().__dict__.pop(self.name, None)


class RefundMode:
    """Temporarily sets the simulator's refund failure mode; ALWAYS restored to "ok", also when the block raises or an assertion fails."""

    def __init__(self, mode: str):
        self.mode = mode

    def __enter__(self):
        P4.refund_mode(self.mode)
        return self

    def __exit__(self, *a):
        P4.refund_mode("ok")


async def after(delay: float, coro):
    await asyncio.sleep(delay)
    return await coro


async def blocked(task: asyncio.Task, seconds: float = 0.8) -> bool:
    done, _ = await asyncio.wait({task}, timeout=seconds)
    return not done


def close_as(token, pid, action, rid=None):
    body = {"action": action, "remark": "ZZTEST race"}
    if rid:
        body["finance_request_id"] = rid
    return H.call("POST", f"/sap/admin/payments/{pid}/close", token, json=body)


def reopen_as(token, adm):
    return H.call("POST", f"/sap/admin/admissions/{adm}/reopen", token, json={"remark": "ZZTEST race"})


def initiate(rid):
    return P4.fin("POST", f"/sap/finance/refunds/{rid}/initiate")


async def status_of(pid):
    return await H.scalar("select status from ams_sap_payments where id = :p", p=pid)


async def n_hist(pid, to, actor=None):
    q = "select count(*) from ams_sap_payment_status_history where payment_id = :p and to_status = :t" + (" and actor_type = :a" if actor else "")
    return await H.scalar(q, p=pid, t=to, a=actor)


async def n_audit(action, entity_id):
    return await H.scalar("select count(*) from ams_audit_logs where action = :a and entity_id = :e", a=action, e=str(entity_id))


async def refund_attempts(pid):
    return await H.scalar("select count(*) from ams_sap_gateway_attempts where payment_id = :p and kind = 'refund_create'", p=pid)


async def refund_hist(rid):
    return [r[0] for r in (await H.sql("select to_status from ams_sap_refund_history where refund_id = :r order by seq", r=rid)).all()]


async def approved(sc, pid, kind):
    return await H.finance_request(sc, kind, payment_id=pid, decision="approve")


async def req_status(rid):
    return await H.scalar("select status from ams_sap_finance_requests where id = :r", r=rid)


# ── 1. two administrators, one Finance approval ────────────────────────────────────────────────────────────────────────

async def t_two_administrators_cannot_both_consume_one_cancellation_approval():
    adm2 = await H.admin_token("adm2")
    for i in range(4):
        sc, p = await P4._unresolved_online(f"c5a{i}")
        rid = await approved(sc, p["id"], "cancellation_confirmation")
        offsets = [(0, 0), (0, 0.02), (0.02, 0), (0, 0.05)][i]
        rs = await asyncio.gather(after(offsets[0], close_as(sc["admin"], p["id"], "cancel", rid)), after(offsets[1], close_as(adm2, p["id"], "cancel", rid)))
        assert sorted(r.status_code for r in rs) == [200, 409], [(r.status_code, r.text[:90]) for r in rs]
        assert await status_of(p["id"]) == "cancelled"
        assert await req_status(rid) == "consumed"
        assert await H.scalar("select consumed_ref from ams_sap_finance_requests where id = :r", r=rid) == f"payment:{p['id']}:cancelled"
        assert await n_hist(p["id"], "cancelled") == 1, "exactly one cancellation transition"
        assert await n_audit("sap.finance_request.consume", rid) == 1, "the approval was consumed exactly once"
        assert await n_audit("sap.payment.cancel", p["id"]) == 1
        assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0


async def t_two_administrators_cannot_both_reopen_on_one_clearance():
    adm2 = await H.admin_token("adm2")
    sc, p = await P4.paid("c5b")
    await P4.reject(sc)
    rid = await H.finance_request(sc, "reopen_clearance", admission_id=sc["admission"], decision="approve")
    rs = await asyncio.gather(reopen_as(sc["admin"], sc["admission"]), reopen_as(adm2, sc["admission"]))
    assert sorted(r.status_code for r in rs) == [200, 409], [(r.status_code, r.text[:90]) for r in rs]
    assert await H.scalar("select reopen_count from ams_sap_semester_admissions where id = :a", a=sc["admission"]) == 1
    assert await H.scalar("select count(*) from ams_sap_admission_reopenings where admission_id = :a", a=sc["admission"]) == 1
    assert await req_status(rid) == "consumed" and await H.scalar("select reopen_seq from ams_sap_finance_requests where id = :r", r=rid) == 1
    assert await n_audit("sap.admission.reopen", sc["admission"]) == 1 and await n_audit("sap.finance_request.consume", rid) == 1
    assert await H.scalar("select status from ams_sap_payments where id = :p", p=p["id"]) == "confirmed", "the payment is untouched"


async def t_consuming_an_approval_waits_for_the_payment_row_lock_and_consumes_nothing_while_blocked():
    sc, p = await P4._unresolved_online("c5c")
    rid = await approved(sc, p["id"], "cancellation_confirmation")
    async with RowLock("ams_sap_payments", p["id"]):
        task = asyncio.create_task(close_as(sc["admin"], p["id"], "cancel", rid))
        assert await blocked(task), "the administrator's close did not wait for the payment row lock"
        assert await req_status(rid) == "approved", "nothing is consumed while the request waits for the lock"
        assert await status_of(p["id"]) in ("created", "initiated", "pending")
    r = await asyncio.wait_for(task, 20)
    assert r.status_code == 200 and await req_status(rid) == "consumed" and await status_of(p["id"]) == "cancelled", r.text


async def t_two_finance_decisions_on_one_request_have_exactly_one_winner_and_the_decision_is_immutable():
    sc, p = await P4._unresolved_online("c5d")
    rid = await H.finance_request(sc, "expiry_confirmation", payment_id=p["id"])
    fin = await H.finance_token()
    rs = await asyncio.gather(*[H.call("POST", f"/sap/finance/requests/{rid}/decision", fin, json={"decision": d, "remark": d}) for d in ("approve", "reject", "approve")])
    assert sorted(r.status_code for r in rs) == [200, 409, 409], [(r.status_code, r.text[:80]) for r in rs]
    winner = next(r for r in rs if r.status_code == 200).json()
    assert await req_status(rid) == winner["status"] and await H.scalar("select decision_remark from ams_sap_finance_requests where id = :r", r=rid) == winner["decision_remark"]
    assert await n_audit("sap.finance_request.decide", rid) == 1


# ── 2. refunds: no duplicate refund, ever ──────────────────────────────────────────────────────────────────────────────

async def t_two_initiations_queued_on_the_payment_lock_create_exactly_one_refund():
    sc, p = await P4.paid("c6a")
    rid = await P4.eligible_refund(sc, p)
    async with RowLock("ams_sap_payments", p["id"]):
        t1, t2 = asyncio.create_task(initiate(rid)), asyncio.create_task(initiate(rid))
        assert await blocked(t1) and await blocked(t2), "both initiations must wait for the payment lock"
        assert await H.scalar("select status from ams_sap_refunds where id = :r", r=rid) == "eligible" and await refund_attempts(p["id"]) == 0
    rs = await asyncio.gather(t1, t2)
    assert sorted(r.status_code for r in rs) == [200, 409], [(r.status_code, r.text[:100]) for r in rs]
    assert await P4.rstatus(rid) == "succeeded"
    assert await refund_attempts(p["id"]) == 1, "the gateway's Create Refund was called exactly once"
    assert await refund_hist(rid) == ["eligible", "submitting", "succeeded"], await refund_hist(rid)
    assert await H.scalar("select count(*) from ams_sap_refunds where payment_id = :p", p=p["id"]) == 1
    assert await status_of(p["id"]) == "confirmed"


async def t_a_second_initiation_during_the_gateway_call_is_refused_and_never_retries_create_refund():
    sc, p = await P4.paid("c6b")
    rid = await P4.eligible_refund(sc, p)

    def slow(orig):
        async def create(request):
            res = await orig(request)
            await asyncio.sleep(0.6)                        # the gateway refunded; its answer is still on its way
            return res
        return create
    with Hook("create_refund", slow):
        first = asyncio.create_task(initiate(rid))
        await asyncio.sleep(0.25)
        assert await P4.rstatus(rid) == "submitting", "the submitting state is committed BEFORE the gateway call (no lock is held during it)"
        second = await initiate(rid)
        r1 = await first
    assert r1.status_code == 200 and second.status_code == 409 and "submitting" in second.text, (r1.text[:100], second.text[:100])
    assert await P4.rstatus(rid) == "succeeded" and await refund_attempts(p["id"]) == 1
    assert await refund_hist(rid) == ["eligible", "submitting", "succeeded"]


async def t_initiate_races_withdraw_and_exactly_one_wins_without_a_gateway_call_for_the_loser():
    outcomes = []
    for i, (d_init, d_wd) in enumerate([(0, 0), (0, 0.01), (0.01, 0), (0, 0.04), (0.04, 0), (0.02, 0.02)]):
        sc, p = await P4.paid(f"c6c{i}")
        rid = await P4.eligible_refund(sc, p)
        ri, rw = await asyncio.gather(after(d_init, initiate(rid)), after(d_wd, H.call("POST", f"/sap/admin/refunds/{rid}/withdraw", sc["admin"], json={"remark": "ZZTEST race"})))
        assert sorted([ri.status_code, rw.status_code]) == [200, 409], (ri.status_code, ri.text[:80], rw.status_code, rw.text[:80])
        final = await P4.rstatus(rid)
        if ri.status_code == 200:
            assert final == "succeeded" and await refund_attempts(p["id"]) == 1 and rw.status_code == 409
        else:
            assert final == "withdrawn" and await refund_attempts(p["id"]) == 0, "a withdrawn refund never reaches the gateway"
        assert await H.scalar("select count(*) from ams_sap_refunds where payment_id = :p", p=p["id"]) == 1
        assert await status_of(p["id"]) == "confirmed"
        outcomes.append(final)
    print(f"      (initiate vs withdraw: {outcomes.count('succeeded')} won by Finance, {outcomes.count('withdrawn')} by the administrator)")


async def t_two_eligibility_decisions_create_one_refund_only():
    adm2 = await H.admin_token("adm2")
    sc, p = await P4.paid("c6d")
    await P4.reject(sc)
    body = {"decision": "eligible", "remark": "ZZTEST race"}
    rs = await asyncio.gather(H.call("POST", f"/sap/admin/payments/{p['id']}/refund-decision", sc["admin"], json=body),
                              H.call("POST", f"/sap/admin/payments/{p['id']}/refund-decision", adm2, json=body))
    assert sorted(r.status_code for r in rs) == [201, 409], [(r.status_code, r.text[:100]) for r in rs]
    assert await H.scalar("select count(*) from ams_sap_refunds where payment_id = :p", p=p["id"]) == 1
    assert await H.scalar("select count(*) from ams_sap_refund_decisions where payment_id = :p and decision = 'eligible'", p=p["id"]) == 1


async def t_retrieve_refund_racing_the_initiation_settles_the_refund_once():
    sc, p = await P4.paid("c6e")
    rid = await P4.eligible_refund(sc, p)

    def slow(orig):
        async def create(request):
            res = await orig(request)
            await asyncio.sleep(0.7)
            return res
        return create
    with Hook("create_refund", slow):
        first = asyncio.create_task(initiate(rid))
        await asyncio.sleep(0.25)
        chk = await P4.fin("POST", f"/sap/finance/refunds/{rid}/check")                  # Retrieve Refund sees the refund the initiation has not heard about yet
        assert chk.status_code == 200 and chk.json()["status"] == "succeeded", chk.text
        r1 = await first
    assert r1.status_code == 200 and r1.json()["status"] == "succeeded", r1.text[:200]
    assert await refund_hist(rid) == ["eligible", "submitting", "succeeded"], "the outcome is recorded exactly once"
    assert await refund_attempts(p["id"]) == 1 and await n_audit("sap.refund.succeeded", rid) == 1


# ── 3. cancellation racing the gateway callback ────────────────────────────────────────────────────────────────────────

async def _invariants_after_cancel_race(p, rid, cancel_status):
    st = await status_of(p["id"])
    assert st in ("gateway_verified", "needs_review"), f"the gateway's success was lost: final status {st}"
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0, "nothing is credited automatically"
    admin_cancelled = await n_hist(p["id"], "cancelled", "admin")
    assert admin_cancelled <= 1
    assert (await req_status(rid) == "consumed") == (admin_cancelled == 1), "the approval is consumed if and only if the cancellation happened"
    if st == "needs_review":
        assert cancel_status == 200 and await H.scalar("select review_reason from ams_sap_payments where id = :p", p=p["id"]) == "late_success_after_close"
    else:
        assert cancel_status in (409,), cancel_status
    assert await H.scalar("select count(*) from ams_sap_gateway_verifications where payment_id = :p and outcome = 'accepted'", p=p["id"]) >= 1
    return st


async def t_admin_cancellation_racing_a_gateway_callback_never_loses_the_success():
    seen = []
    for i, (d_cancel, d_cb) in enumerate([(0, 0), (0, 0.01), (0.01, 0), (0, 0.03), (0.03, 0), (0, 0.06), (0.06, 0), (0.02, 0.02)]):
        sc, p = await P4._unresolved_online(f"c7a{i}")
        rid = await approved(sc, p["id"], "cancellation_confirmation")

        async def callback():
            H.simulator().set_outcome(p["ref"], "success")
            return await H.deliver(p["ref"])
        rc, rb = await asyncio.gather(after(d_cancel, close_as(sc["admin"], p["id"], "cancel", rid)), after(d_cb, callback()))
        assert rb.status_code == 200, rb.text
        seen.append(await _invariants_after_cancel_race(p, rid, rc.status_code))
    print(f"      (cancel vs callback: {seen.count('gateway_verified')} verified-first, {seen.count('needs_review')} cancelled-first -> review)")


async def t_a_callback_that_arrives_first_invalidates_the_approval_even_while_the_cancellation_waits():
    """Deterministic: the administrator's own gateway check answers 'pending', then - before the administrator's transaction - the callback is fully
    processed. The cancellation must then be refused (payment verified; the approval is stale) and nothing is consumed."""
    sc, p = await P4._unresolved_online("c7b")
    rid = await approved(sc, p["id"], "cancellation_confirmation")
    state = {"n": 0}

    def make(orig):
        async def query(ref):
            state["n"] += 1
            if state["n"] == 1 and ref == p["ref"]:
                st = await orig(ref)                                      # the administrator's check: the gateway says "pending" ...
                H.simulator().set_outcome(ref, "success")
                state["cb"] = await H.deliver(ref)                        # ... and only then the success callback is processed completely (asserted AFTER the operation:
                return st                                                 #     an assertion raised inside the gateway call would be reported as a gateway error)
            return await orig(ref)
        return query
    with Hook("query_status", make):
        r = await close_as(sc["admin"], p["id"], "cancel", rid)
    cb = state["cb"]
    assert cb.status_code == 200 and cb.json()["outcome"] == "verified", cb.text
    assert r.status_code == 409, r.text
    assert await status_of(p["id"]) == "gateway_verified" and await req_status(rid) == "approved" and await n_hist(p["id"], "cancelled") == 0


async def t_a_cancellation_that_commits_first_turns_the_late_callback_into_a_review_case():
    sc, p = await P4._unresolved_online("c7c")
    rid = await approved(sc, p["id"], "cancellation_confirmation")
    async with RowLock("ams_sap_payments", p["id"]):
        cancel = asyncio.create_task(close_as(sc["admin"], p["id"], "cancel", rid))
        assert await blocked(cancel)
        H.simulator().set_outcome(p["ref"], "success")
        callback = asyncio.create_task(H.deliver(p["ref"]))             # the callback is processed while the administrator waits on the same lock
        await asyncio.sleep(0.3)
    rc, rb = await asyncio.gather(cancel, callback)
    assert rb.status_code == 200
    st = await _invariants_after_cancel_race(p, rid, rc.status_code)
    assert st in ("gateway_verified", "needs_review")


async def t_student_cancellation_racing_a_gateway_callback_never_loses_the_success():
    seen = []
    for i, (d_cancel, d_cb) in enumerate([(0, 0), (0, 0.02), (0.02, 0), (0, 0.05), (0.05, 0), (0.03, 0.03)]):
        sc = await H.scenario(f"c7d{i}")
        await H.to_payable(sc)
        p = (await H.start_online(sc)).json()
        H.simulator().keep_open(p["ref"])

        async def callback():
            H.simulator().set_outcome(p["ref"], "success")
            return await H.deliver(p["ref"])
        rc, rb = await asyncio.gather(after(d_cancel, H.call("POST", f"/sap/student/payments/{p['id']}/cancel", sc["token"])), after(d_cb, callback()))
        assert rb.status_code == 200 and rc.status_code in (200, 409, 503), (rb.text[:100], rc.status_code, rc.text[:100])
        st = await status_of(p["id"])
        assert st in ("gateway_verified", "needs_review"), f"success lost: {st}"
        assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0
        if st == "needs_review":
            assert rc.status_code == 200 and await n_hist(p["id"], "cancelled", "student") == 1
        else:
            assert await n_hist(p["id"], "cancelled") == 0
        seen.append(st)
    print(f"      (student cancel vs callback: {seen.count('gateway_verified')} verified, {seen.count('needs_review')} cancelled-then-review)")


async def t_identical_callbacks_delivered_together_are_idempotent():
    sc, p = await P4._unresolved_online("c7e")
    H.simulator().set_outcome(p["ref"], "success")
    rs = await asyncio.gather(*[H.deliver(p["ref"]) for _ in range(5)])
    assert all(r.status_code == 200 for r in rs), [r.status_code for r in rs]
    assert await status_of(p["id"]) == "gateway_verified" and await n_hist(p["id"], "gateway_verified") == 1, "one verification transition"
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0
    assert await H.scalar("select count(*) from ams_sap_payments where obligation_id = :o", o=sc["obligation"]) == 1


# ── 4. reconciliation racing an administrator ──────────────────────────────────────────────────────────────────────────

async def t_a_closed_order_expires_once_whether_the_sweep_or_the_administrator_gets_there_first():
    adm2 = await H.admin_token("adm2")
    for i, (d_sweep, d_admin) in enumerate([(0, 0), (0, 0.02), (0.02, 0), (0.05, 0)]):
        sc, p = await P4._unresolved_online(f"c8a{i}")
        H.simulator().keep_open(p["ref"], False)                          # the gateway says: order closed
        rid = await approved(sc, p["id"], "expiry_confirmation")
        await H.sql("update ams_sap_payments set expires_at = now() - interval '5 minutes', next_reconcile_at = null where id = :p", p=p["id"])

        async def sweep():
            async with H.AsyncSessionLocal() as db:
                return await expiry.sweep(db, 50)
        _, r = await asyncio.gather(after(d_sweep, sweep()), after(d_admin, close_as(adm2, p["id"], "expire", rid)))
        assert r.status_code in (200, 409), r.text
        assert await status_of(p["id"]) == "expired" and await n_hist(p["id"], "expired") == 1, "exactly one expiry transition"
        admin_expired = await n_hist(p["id"], "expired", "admin")
        assert (await req_status(rid) == "consumed") == (admin_expired == 1) == (r.status_code == 200), "approval consumed if and only if the administrator expired it"


async def t_an_inconclusive_sweep_never_overrides_the_administrators_manual_expiry():
    sc, p = await P4._unresolved_online("c8b")                            # the gateway cannot say the order is closed
    rid = await approved(sc, p["id"], "expiry_confirmation")
    await H.sql("update ams_sap_payments set expires_at = now() - interval '5 minutes', next_reconcile_at = null where id = :p", p=p["id"])

    async def sweep():
        async with H.AsyncSessionLocal() as db:
            return await expiry.sweep(db, 50)
    out, r = await asyncio.gather(sweep(), close_as(sc["admin"], p["id"], "expire", rid))
    assert r.status_code == 200, r.text
    assert await status_of(p["id"]) == "expired" and await n_hist(p["id"], "expired") == 1 and await n_hist(p["id"], "expired", "admin") == 1
    assert await req_status(rid) == "consumed"
    assert await H.scalar("select gateway_conclusive from ams_sap_payments where id = :p", p=p["id"]) is False, "tracking continues: a late success is still found"


async def t_reconciliation_never_pulls_back_a_payment_the_administrator_is_resolving():
    sc, p = await P4._unresolved_online("c8c")
    rid = await approved(sc, p["id"], "expiry_confirmation")
    assert (await P4._expire(sc, p["id"], rid)).status_code == 200
    H.simulator().set_outcome(p["ref"], "success")
    assert (await H.deliver(p["ref"])).status_code == 200
    assert await status_of(p["id"]) == "needs_review"
    rec, r = await asyncio.gather(reconciliation.run_reconciliation("admin", recheck_after=timedelta(0)),
                                  H.call("POST", f"/sap/admin/payments/{p['id']}/resolve-review", sc["admin"], json={"decision": "reinstate", "remark": "ZZTEST race"}))
    assert rec["status"] in ("completed", "already_running") and r.status_code == 200, (rec, r.text)
    assert await status_of(p["id"]) == "gateway_verified", "the administrator's resolution stands"
    assert await n_hist(p["id"], "gateway_verified") == 1 and await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0


async def t_only_one_reconciliation_pass_runs_at_a_time():
    sc, p = await P4._unresolved_online("c8d")
    rid = await approved(sc, p["id"], "expiry_confirmation")
    assert (await P4._expire(sc, p["id"], rid)).status_code == 200      # an expired payment that reconciliation keeps polling

    def slow(orig):
        async def query(ref):
            await asyncio.sleep(0.8)
            return await orig(ref)
        return query
    before = await H.scalar("select count(*) from ams_sap_reconciliation_runs")
    with Hook("query_status", slow):
        a = asyncio.create_task(reconciliation.run_reconciliation("admin", recheck_after=timedelta(0)))
        await asyncio.sleep(0.3)
        b = await reconciliation.run_reconciliation("admin", recheck_after=timedelta(0))
        assert await H.scalar("select count(*) from ams_sap_reconciliation_runs where status = 'running'") == 1, "exactly one pass is running"
        a = await a
    assert b["status"] == "already_running" and a["status"] == "completed", (a["status"], b["status"])
    assert await H.scalar("select count(*) from ams_sap_reconciliation_runs") == before + 1 and await H.scalar("select count(*) from ams_sap_reconciliation_runs where status = 'running'") == 0


# ── 5. gateway status changing while reconciliation is processing ──────────────────────────────────────────────────────

async def t_a_stale_closed_answer_never_expires_a_payment_that_the_callback_settled_meanwhile():
    sc, p = await P4._unresolved_online("c9a")
    H.simulator().keep_open(p["ref"], False)                              # the gateway would say: closed
    await H.sql("update ams_sap_payments set expires_at = now() - interval '5 minutes', next_reconcile_at = null where id = :p", p=p["id"])
    state = {"n": 0}

    def make(orig):
        async def query(ref):
            state["n"] += 1
            if state["n"] == 1 and ref == p["ref"]:
                st = await orig(ref)                                      # the sweep's answer: pending / closed
                H.simulator().set_outcome(ref, "success")
                cb = await H.deliver(ref)                                 # the success callback is fully processed before the sweep applies its answer
                state["cb"] = cb                                          # (asserted after the sweep: an assertion inside the gateway call would be reported as a gateway error)
                return st
            return await orig(ref)
        return query
    with Hook("query_status", make):
        async with H.AsyncSessionLocal() as db:
            out = await expiry.sweep(db, 50)
    cb = state["cb"]
    assert cb.status_code == 200 and cb.json()["outcome"] == "late_success_after_expiry", (cb.status_code, cb.text[:200])        # past SAP's own deadline a success is a REVIEW case (existing rule)
    assert "gateway_error" not in out, out
    assert await status_of(p["id"]) == "needs_review" and await H.scalar("select review_reason from ams_sap_payments where id = :p", p=p["id"]) == "late_success_after_expiry"
    assert await n_hist(p["id"], "expired") == 0 and await n_hist(p["id"], "needs_review") == 1, "the stale 'closed' answer did not expire it and did not move it again"
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0


async def t_a_stale_answer_never_moves_a_review_case_back_when_the_gateway_changes_during_a_reconciliation_pass():
    sc, p = await P4._unresolved_online("c9b")
    H.simulator().keep_open(p["ref"], False)
    rid = await approved(sc, p["id"], "expiry_confirmation")
    assert (await P4._expire(sc, p["id"], rid)).status_code == 200      # expired, still tracked by reconciliation
    state = {"n": 0}

    def make(orig):
        async def query(ref):
            state["n"] += 1
            if state["n"] == 1 and ref == p["ref"]:
                st = await orig(ref)                                      # the pass's answer: still pending
                H.simulator().set_outcome(ref, "success")
                state["cb"] = await H.deliver(ref)                        # then the late success arrives and is processed first (asserted after the pass)
                return st
            return await orig(ref)
        return query
    with Hook("query_status", make):
        res = await reconciliation.run_reconciliation("admin", recheck_after=timedelta(0))
    assert res["status"] == "completed", res
    assert state["cb"].status_code == 200, state["cb"].text
    assert await status_of(p["id"]) == "needs_review" and await H.scalar("select review_reason from ams_sap_payments where id = :p", p=p["id"]) == "late_success_after_close"
    assert await n_hist(p["id"], "needs_review") == 1 and await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0


async def t_a_gateway_that_flips_to_success_between_two_polls_is_found_by_the_next_pass_exactly_once():
    sc, p = await P4._unresolved_online("c9c")
    H.simulator().keep_open(p["ref"], False)
    rid = await approved(sc, p["id"], "expiry_confirmation")
    assert (await P4._expire(sc, p["id"], rid)).status_code == 200
    first = await reconciliation.run_reconciliation("admin", recheck_after=timedelta(0))
    assert first["status"] == "completed" and await status_of(p["id"]) == "expired"
    H.simulator().set_outcome(p["ref"], "success")                        # the gateway's record changes WITHOUT any callback
    second, third = await asyncio.gather(reconciliation.run_reconciliation("admin", recheck_after=timedelta(0)), reconciliation.run_reconciliation("admin", recheck_after=timedelta(0)))
    assert sorted([second["status"], third["status"]]) in (["already_running", "completed"], ["completed", "completed"]), (second["status"], third["status"])
    if "already_running" in (second["status"], third["status"]):
        await reconciliation.run_reconciliation("admin", recheck_after=timedelta(0))
    assert await status_of(p["id"]) == "needs_review"
    assert await n_hist(p["id"], "needs_review") == 1, "the late success becomes a review case exactly once, however many passes ran"
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0


# ── 6. the remaining scenarios (Phase 5C) ──────────────────────────────────────────────────────────────────────────────────

async def n_conf(pid=None, obligation=None):
    if pid:
        return await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=pid)
    return await H.scalar("select count(*) from ams_sap_payment_confirmations where obligation_id = :o", o=obligation)


async def t_reopening_racing_a_refund_decision_and_initiation_never_leaves_a_reopened_admission_with_a_refund():
    outcomes = []
    for i, (d_chain, d_reopen) in enumerate([(0, 0), (0, 0.02), (0.02, 0), (0.05, 0), (0, 0.05), (0.03, 0.03)]):
        sc, p = await P4.paid(f"d1{i}")
        await P4.reject(sc)
        rid_clear = await H.finance_request(sc, "reopen_clearance", admission_id=sc["admission"], decision="approve")

        async def chain():                                                      # SAP Admin decides eligibility, then Finance initiates
            dec = await P4.refund_decision(sc, p["id"])
            ini = None
            if dec.status_code == 201:
                ini = await initiate(dec.json()["refund"]["id"])
            return dec, ini
        (dec, ini), ro = await asyncio.gather(after(d_chain, chain()), after(d_reopen, reopen_as(sc["admin"], sc["admission"])))
        adm = await H.scalar("select status from ams_sap_semester_admissions where id = :a", a=sc["admission"])
        n_ref = await H.scalar("select count(*) from ams_sap_refunds where payment_id = :p", p=p["id"])
        ob = await H.scalar("select status from ams_sap_fee_obligations where id = :o", o=sc["obligation"])
        if ro.status_code == 200:                                               # the reopening won: no refund may exist, the paid obligation still stands
            assert dec.status_code == 409 and n_ref == 0 and adm != "rejected" and ob == "paid", (dec.status_code, n_ref, adm, ob)
            assert await req_status(rid_clear) == "consumed"
            outcomes.append("reopened")
        else:                                                                   # the refund path won: the admission stays rejected, the refund completes, the clearance is unused
            assert ro.status_code == 409 and dec.status_code == 201 and adm == "rejected", (ro.status_code, dec.status_code, adm)
            assert ini is not None and ini.status_code == 200 and n_ref == 1 and await refund_attempts(p["id"]) == 1
            assert await req_status(rid_clear) == "approved", "a refused reopening consumes nothing"
            outcomes.append("refunded")
        assert not (adm != "rejected" and n_ref), "an admission is never reopened while a refund exists for its payment"
        assert await status_of(p["id"]) == "confirmed"
    print(f"      (reopen vs refund decision+initiation: {outcomes.count('reopened')} reopened first, {outcomes.count('refunded')} refund first)")


async def t_a_reopening_is_refused_while_the_refund_is_in_flight_and_nothing_is_consumed():
    sc, p = await P4.paid("d1z")
    await P4.reject(sc)
    rid_clear = await H.finance_request(sc, "reopen_clearance", admission_id=sc["admission"], decision="approve")
    dec = await P4.refund_decision(sc, p["id"])
    assert dec.status_code == 201
    rid = dec.json()["refund"]["id"]

    def slow(orig):
        async def create(request):
            res = await orig(request)
            await asyncio.sleep(0.7)
            return res
        return create
    with Hook("create_refund", slow):
        first = asyncio.create_task(initiate(rid))
        await asyncio.sleep(0.3)
        ro = await reopen_as(sc["admin"], sc["admission"])
        assert ro.status_code == 409 and "refund" in ro.text.lower(), ro.text[:200]
        r1 = await first
    assert r1.status_code == 200 and await req_status(rid_clear) == "approved"
    assert await H.scalar("select status from ams_sap_semester_admissions where id = :a", a=sc["admission"]) == "rejected"


async def t_confirmation_racing_the_admission_closure_is_consistent_because_a_verified_payment_blocks_closing():
    for i, (d_conf, d_close, kind) in enumerate([(0, 0, "cancel"), (0, 0.02, "reject"), (0.02, 0, "cancel"), (0.04, 0, "reject")]):
        sc, p = await P4._unresolved_online(f"d2{i}")
        H.simulator().set_outcome(p["ref"], "success")
        assert (await H.deliver(p["ref"])).json()["outcome"] == "verified"
        rc, rx = await asyncio.gather(after(d_conf, H.call("POST", f"/sap/admin/payments/{p['id']}/confirm", sc["admin"], json={})),
                                      after(d_close, H.call("POST", f"/sap/admin/admissions/{sc['admission']}/{kind}", sc["admin"], json={"remark": "ZZTEST race"})))
        adm = await H.scalar("select status from ams_sap_semester_admissions where id = :a", a=sc["admission"])
        ob = await H.scalar("select status from ams_sap_fee_obligations where id = :o", o=sc["obligation"])
        st = await status_of(p["id"])
        assert rc.status_code in (200, 409) and rx.status_code in (200, 409), (rc.status_code, rx.status_code)
        if rc.status_code == 200:
            assert st == "confirmed" and ob == "paid" and await n_conf(p["id"]) == 1
            assert adm != "cancelled", "a confirmed payment is never left under a cancelled admission"
            if kind == "cancel":
                assert rx.status_code == 409
        else:                                                                   # the closure won first: the payment can no longer be confirmed
            assert rx.status_code == 200 and st != "confirmed" and await n_conf(p["id"]) == 0 and ob != "paid", (rc.text[:100], st, ob)
        assert (ob == "paid") == (await n_conf(obligation=sc["obligation"]) == 1), "the obligation is paid if and only if one confirmation exists"


async def t_confirming_one_payment_while_another_payment_of_the_obligation_is_reinstated_confirms_only_one():
    sc = await H.scenario("d3a")
    await H.to_payable(sc)
    p1 = (await H.start_online(sc)).json()
    H.simulator().keep_open(p1["ref"], False)
    await H.sql("update ams_sap_payments set expires_at = now() - interval '5 minutes', next_reconcile_at = null where id = :p", p=p1["id"])
    async with H.AsyncSessionLocal() as db:
        await expiry.sweep(db, 50)
    assert await status_of(p1["id"]) == "expired"
    p2 = (await H.start_online(sc)).json()                                    # the student pays again ...
    H.simulator().set_outcome(p1["ref"], "success")
    assert (await H.deliver(p1["ref"])).status_code == 200                      # ... but the FIRST attempt's late success arrives: held for review
    assert await status_of(p1["id"]) == "needs_review"
    H.simulator().set_outcome(p2["ref"], "success")
    assert (await H.deliver(p2["ref"])).json()["outcome"] == "verified"
    r2, r1 = await asyncio.gather(H.call("POST", f"/sap/admin/payments/{p2['id']}/confirm", sc["admin"], json={}),
                                  H.call("POST", f"/sap/admin/payments/{p1['id']}/resolve-review", sc["admin"], json={"decision": "reinstate", "remark": "ZZTEST race"}))
    assert r2.status_code in (200, 409) and r1.status_code in (200, 409), (r2.text[:100], r1.text[:100])
    late = await H.call("POST", f"/sap/admin/payments/{p1['id']}/confirm", sc["admin"], json={})
    confirmed = [x for x in (p1["id"], p2["id"]) if await status_of(x) == "confirmed"]
    assert len(confirmed) == 1 and await n_conf(obligation=sc["obligation"]) == 1, "exactly one payment is ever confirmed for the obligation"
    assert await H.scalar("select status from ams_sap_fee_obligations where id = :o", o=sc["obligation"]) == "paid"
    other = p1["id"] if confirmed[0] == p2["id"] else p2["id"]
    assert await status_of(other) != "confirmed" and (late.status_code == 409 or confirmed[0] == p1["id"]), (late.text[:100], await status_of(other))
    # and two administrators confirming the same verified payment together: one confirmation, the other call is an idempotent replay or refused
    sc2, q = await P4._unresolved_online("d3b")
    H.simulator().set_outcome(q["ref"], "success")
    assert (await H.deliver(q["ref"])).json()["outcome"] == "verified"
    adm2 = await H.admin_token("adm2")
    ra, rb = await asyncio.gather(H.call("POST", f"/sap/admin/payments/{q['id']}/confirm", sc2["admin"], json={}), H.call("POST", f"/sap/admin/payments/{q['id']}/confirm", adm2, json={}))
    assert sorted([ra.status_code, rb.status_code])[0] == 200 and await n_conf(q["id"]) == 1 and await status_of(q["id"]) == "confirmed"
    assert await n_audit("sap.payment.confirm", q["id"]) == 1, "the confirmation is audited once"


async def t_resolve_unknown_racing_check_settles_an_unknown_refund_exactly_once():
    # (a) the gateway DID refund (the answer was lost): Retrieve Refund is authoritative, so no manual resolution can contradict it
    for i, (d_check, d_res) in enumerate([(0, 0), (0, 0.03), (0.03, 0), (0.06, 0)]):
        sc, p = await P4.paid(f"d4a{i}")
        rid = await P4.eligible_refund(sc, p)
        with RefundMode("timeout_after_create"):
            assert (await initiate(rid)).status_code == 200 and await P4.rstatus(rid) == "unknown"
        body = {"resolution": "confirmed_not_created", "remark": "ZZTEST race", "verified_with_gateway_provider": True}
        rk, rr = await asyncio.gather(after(d_check, P4.fin("POST", f"/sap/finance/refunds/{rid}/check")), after(d_res, P4.fin("POST", f"/sap/finance/refunds/{rid}/resolve", json=body)))
        assert await P4.rstatus(rid) == "succeeded", (rk.text[:100], rr.text[:100])
        assert rr.status_code == 409, "the gateway's answer wins over a manual 'not created'"
        hist = await refund_hist(rid)
        assert hist.count("succeeded") == 1 and "failed" not in hist, hist
        assert await H.scalar("select resolution from ams_sap_refunds where id = :r", r=rid) is None and await refund_attempts(p["id"]) == 1
    # (b) the gateway never received the request: the checks change nothing and exactly one resolution is recorded
    sc, p = await P4.paid("d4b")
    rid = await P4.eligible_refund(sc, p)
    with RefundMode("timeout_before_create"):
        assert (await initiate(rid)).status_code == 200 and await P4.rstatus(rid) == "unknown"
    body = {"resolution": "confirmed_not_created", "remark": "ZZTEST race", "verified_with_gateway_provider": True}
    rs = await asyncio.gather(P4.fin("POST", f"/sap/finance/refunds/{rid}/check"), P4.fin("POST", f"/sap/finance/refunds/{rid}/resolve", json=body),
                              P4.fin("POST", f"/sap/finance/refunds/{rid}/resolve", json=body), P4.fin("POST", f"/sap/finance/refunds/{rid}/check"))
    assert sorted(r.status_code for r in rs[1:3]) == [200, 409], [(r.status_code, r.text[:80]) for r in rs]
    assert await P4.rstatus(rid) == "failed" and (await refund_hist(rid)).count("failed") == 1
    assert await n_audit("sap.refund.resolve", rid) == 1 and await refund_attempts(p["id"]) == 1, "one resolution, and Create Refund was never retried"
    # (c0) with Retrieve Refund unavailable a valid controlled resolution succeeds (regression: it failed with MissingGreenlet after the gateway error rolled the session back)
    sc, p = await P4.paid("d4z")
    rid = await P4.eligible_refund(sc, p)
    with RefundMode("timeout_before_create"):
        assert (await initiate(rid)).status_code == 200
    H.simulator().refund_query_down = True
    try:
        r0 = await P4.fin("POST", f"/sap/finance/refunds/{rid}/resolve", json=body)
    finally:
        H.simulator().refund_query_down = False
    assert r0.status_code == 200 and r0.json()["status"] == "failed" and r0.json()["resolution"] == "confirmed_not_created", r0.text[:200]
    # (c) with Retrieve Refund unavailable the controlled resolution is the only way out, and a racing check changes nothing
    sc, p = await P4.paid("d4c")
    rid = await P4.eligible_refund(sc, p)
    with RefundMode("timeout_before_create"):
        assert (await initiate(rid)).status_code == 200
    H.simulator().refund_query_down = True
    try:
        rk, rr = await asyncio.gather(P4.fin("POST", f"/sap/finance/refunds/{rid}/check"), P4.fin("POST", f"/sap/finance/refunds/{rid}/resolve", json=body))
    finally:
        H.simulator().refund_query_down = False
    assert rk.status_code in (200, 503) and rr.status_code == 200 and await P4.rstatus(rid) == "failed", (rk.text[:100], rr.text[:100])


async def t_concurrent_payment_starts_with_one_idempotency_key_create_one_payment_and_one_checkout():
    sc = await H.scenario("d5a")
    await H.to_payable(sc)
    key = "ZZTESTKEY" + "a" * 20
    rs = await asyncio.gather(*[H.start_online(sc, key=key) for _ in range(5)])
    assert all(r.status_code == 201 for r in rs), [(r.status_code, r.text[:80]) for r in rs]
    ids = {r.json()["id"] for r in rs}
    assert len(ids) == 1, "every replay returns the same payment"
    assert sum(1 for r in rs if r.json()["created"]) == 1, "exactly one request created it; the rest are replays"
    assert await H.scalar("select count(*) from ams_sap_payments where obligation_id = :o", o=sc["obligation"]) == 1
    pid = ids.pop()
    assert await H.scalar("select count(*) from ams_sap_gateway_attempts where payment_id = :p and kind = 'checkout'", p=pid) == 1, "the gateway checkout was created once"
    # different keys at the same moment: exactly one payment may be open
    sc2 = await H.scenario("d5b")
    await H.to_payable(sc2)
    rs = await asyncio.gather(*[H.start_online(sc2, key=f"ZZTESTKEY{i}" + "b" * 20) for i in range(4)])
    assert sorted(r.status_code for r in rs) == [201, 409, 409, 409], [(r.status_code, r.text[:80]) for r in rs]
    assert await H.scalar("select count(*) from ams_sap_payments where obligation_id = :o and status in ('created','initiated','pending')", o=sc2["obligation"]) == 1
    assert await H.scalar("select count(*) from ams_sap_payments where obligation_id = :o", o=sc2["obligation"]) == 1


async def t_a_refund_decision_on_an_unconfirmed_payment_never_deadlocks_with_closing_the_admission():
    """`admission.close` locks obligation -> admission -> payment (an offline claim in `awaiting_evidence` is the status it locks LAST). A refund decision takes the payment
    lock first; if it then took obligation / admission locks for a payment that cannot qualify, the two would wait on each other. Forced deterministically: the decision
    queues on the payment lock first, the close takes obligation + admission and queues on the same payment, then the lock is released."""
    for i, kind in enumerate(("reject", "cancel")):
        sc = await H.scenario(f"d7{i}")
        await H.to_payable(sc)
        p = (await H.start_offline(sc)).json()
        assert p["status"] == "awaiting_evidence", p["status"]
        async with RowLock("ams_sap_payments", p["id"]):
            dec = asyncio.create_task(H.call("POST", f"/sap/admin/payments/{p['id']}/refund-decision", sc["admin"], json={"decision": "eligible", "remark": "ZZTEST race"}))
            await asyncio.sleep(0.4)
            cls = asyncio.create_task(H.call("POST", f"/sap/admin/admissions/{sc['admission']}/{kind}", sc["admin"], json={"remark": "ZZTEST race"}))
            await asyncio.sleep(0.6)
            assert not dec.done() and not cls.done(), "both must be waiting on the payment lock"
        rd, rc = await asyncio.wait_for(asyncio.gather(dec, cls), 30)          # a deadlock would be detected by PostgreSQL within ~1 s and surface as an error here
        assert rd.status_code == 409 and "online" in rd.text.lower(), (rd.status_code, rd.text[:140])
        assert rc.status_code == 200, (rc.status_code, rc.text[:140])
        assert await status_of(p["id"]) == "cancelled", "the close cancelled the open claim"
        assert await H.scalar("select status from ams_sap_semester_admissions where id = :a", a=sc["admission"]) == ("rejected" if kind == "reject" else "cancelled")
        assert await H.scalar("select count(*) from ams_sap_refunds where payment_id = :p", p=p["id"]) == 0
        assert await H.scalar("select count(*) from ams_sap_refund_decisions where payment_id = :p", p=p["id"]) == 0
    # and the decision on a CONFIRMED payment still takes its locks and keeps the reopening protection (test 6a above covers the race itself)


TESTS = [
    ("1a: two administrators, one cancellation approval -> exactly one consumes it (4 interleavings)", t_two_administrators_cannot_both_consume_one_cancellation_approval),
    ("1b: two administrators, one reopening clearance -> exactly one reopening", t_two_administrators_cannot_both_reopen_on_one_clearance),
    ("1c: consuming waits on the payment row lock and consumes nothing while blocked", t_consuming_an_approval_waits_for_the_payment_row_lock_and_consumes_nothing_while_blocked),
    ("1d: concurrent Finance decisions on one request -> one winner, decision immutable", t_two_finance_decisions_on_one_request_have_exactly_one_winner_and_the_decision_is_immutable),
    ("2a: two initiations queued on the payment lock -> exactly one refund / one gateway call", t_two_initiations_queued_on_the_payment_lock_create_exactly_one_refund),
    ("2b: second initiation during the gateway call refused; Create Refund never retried", t_a_second_initiation_during_the_gateway_call_is_refused_and_never_retries_create_refund),
    ("2c: initiate vs withdraw (6 interleavings) -> one winner, no gateway call for the loser", t_initiate_races_withdraw_and_exactly_one_wins_without_a_gateway_call_for_the_loser),
    ("2d: two eligibility decisions -> one refund", t_two_eligibility_decisions_create_one_refund_only),
    ("2e: Retrieve Refund racing the initiation settles the refund once", t_retrieve_refund_racing_the_initiation_settles_the_refund_once),
    ("3a: admin cancellation vs callback (8 interleavings) -> success never lost, approval consumed iff cancelled", t_admin_cancellation_racing_a_gateway_callback_never_loses_the_success),
    ("3b: callback processed while the cancellation's gateway check is in flight -> cancellation refused", t_a_callback_that_arrives_first_invalidates_the_approval_even_while_the_cancellation_waits),
    ("3c: callback and cancellation queued on the same payment lock", t_a_cancellation_that_commits_first_turns_the_late_callback_into_a_review_case),
    ("3d: student cancellation vs callback (6 interleavings) -> success never lost", t_student_cancellation_racing_a_gateway_callback_never_loses_the_success),
    ("3e: five identical callbacks together -> one verification (idempotent)", t_identical_callbacks_delivered_together_are_idempotent),
    ("4a: sweep vs manual expiry on a closed order (4 interleavings) -> one expiry; consumed iff admin", t_a_closed_order_expires_once_whether_the_sweep_or_the_administrator_gets_there_first),
    ("4b: inconclusive sweep never overrides the administrator's manual expiry", t_an_inconclusive_sweep_never_overrides_the_administrators_manual_expiry),
    ("4c: reconciliation never pulls back a payment the administrator is resolving", t_reconciliation_never_pulls_back_a_payment_the_administrator_is_resolving),
    ("4d: only one reconciliation pass runs at a time", t_only_one_reconciliation_pass_runs_at_a_time),
    ("5a: stale 'closed' answer never expires a payment the callback settled meanwhile (-> review)", t_a_stale_closed_answer_never_expires_a_payment_that_the_callback_settled_meanwhile),
    ("5b: stale answer never moves a review case when the gateway changes mid-pass", t_a_stale_answer_never_moves_a_review_case_back_when_the_gateway_changes_during_a_reconciliation_pass),
    ("5c: gateway flips to success between passes -> found once by concurrent passes", t_a_gateway_that_flips_to_success_between_two_polls_is_found_by_the_next_pass_exactly_once),
    ("6a: reopening vs refund decision + initiation (6 interleavings) -> never a reopened admission with a refund", t_reopening_racing_a_refund_decision_and_initiation_never_leaves_a_reopened_admission_with_a_refund),
    ("6b: reopening refused while the refund is in flight; nothing consumed", t_a_reopening_is_refused_while_the_refund_is_in_flight_and_nothing_is_consumed),
    ("6c: confirmation vs admission closure (4 interleavings) -> consistent; a verified payment blocks closing", t_confirmation_racing_the_admission_closure_is_consistent_because_a_verified_payment_blocks_closing),
    ("6d: confirming one payment while another of the obligation is reinstated -> only one confirmed", t_confirming_one_payment_while_another_payment_of_the_obligation_is_reinstated_confirms_only_one),
    ("6e: resolve_unknown vs check -> one settlement; the gateway's answer wins; Create Refund never retried", t_resolve_unknown_racing_check_settles_an_unknown_refund_exactly_once),
    ("6f: concurrent payment starts: one idempotency key -> one payment/checkout; different keys -> one open payment", t_concurrent_payment_starts_with_one_idempotency_key_create_one_payment_and_one_checkout),
    ("7a: refund decision on an unconfirmed payment vs closing the admission -> no deadlock; decision refused, close succeeds", t_a_refund_decision_on_an_unconfirmed_payment_never_deadlocks_with_closing_the_admission),
]

if __name__ == "__main__":
    entry("SAP Phase 5A - concurrency and race conditions", TESTS)
