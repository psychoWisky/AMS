"""SAP Phase 2 — pre-commit correction wave: structure binding (H1), payment expiry / recovery / races (H2), calendar-delete guard (H3),
callback ingestion bounds (M3), harness target refusal (M4), stale-state revalidation (M6), backward target (M1).

Run:  cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_corrections        (disposable database; see tests/sap_harness.py)"""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
import asyncio
import hashlib
import uuid
from types import SimpleNamespace

from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.config import settings
from app.core.sap import admission as adm_svc, expiry
from app.core.sap.ratelimit import public_limiter
from app.core.security import create_access_token
from app.models.user import RefreshToken, UserRole
from tests import sap_target_guard as G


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


async def online(sc, key=None):
    r = await H.start_online(sc, key)
    assert r.status_code == 201, r.text
    sc["pay"] = r.json()
    return r.json()


async def backdate(pid, minutes=5):
    await H.sql("update ams_sap_payments set expires_at = now() - make_interval(mins => :m) where id = :p", m=minutes, p=pid)


async def status(pid):
    return await H.scalar("select status from ams_sap_payments where id = :p", p=pid)


async def history(pid):
    return [r[0] for r in (await H.sql("select to_status from ams_sap_payment_status_history where payment_id = :p order by seq", p=pid)).all()]


async def by_ref(sc, p):
    return await H.call("GET", f"/sap/student/payments/by-ref/{p['ref']}", sc["token"])


# ── H2: expiry ─────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_expiry_is_configured_and_visible():
    sc = await payable("ex1")
    p = await online(sc)
    exp = await H.scalar("select extract(epoch from (expires_at - created_at))/60 from ams_sap_payments where id = :p", p=p["id"])
    assert round(float(exp)) == settings.sap_payment_expiry_minutes, exp
    v = (await H.call("GET", f"/sap/student/payments", sc["token"])).json()[0]
    assert v["expires_at"] and v["can_cancel"] is True


async def t_unresolved_payment_expires_and_releases_the_slot():
    sc = await payable("ex2")
    p = await online(sc)
    await backdate(p["id"])
    r = await by_ref(sc, p)                                     # the student's status poll enforces expiry on the backend
    assert r.status_code == 200 and r.json()["status"] == "expired", r.text
    assert (await history(p["id"]))[-1] == "expired"
    p2 = await online(sc)                                        # the open-payment slot was released: a new payment can start
    assert p2["id"] != p["id"] and await status(p2["id"]) == "initiated"
    assert await status(p["id"]) == "expired", "the expired payment is kept as history"


async def t_late_success_goes_to_review_and_is_never_credited():
    sc = await payable("ex3")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success")
    await backdate(p["id"])
    r = await H.deliver(p["ref"])
    assert r.status_code == 200 and r.json()["outcome"] == "late_success_after_expiry", r.text
    assert await status(p["id"]) == "needs_review"
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0
    assert await H.scalar("select status from ams_sap_fee_obligations where id = :o", o=sc["obligation"]) == "issued"
    assert await H.scalar("select count(*) from ams_sap_gateway_verifications where payment_id = :p", p=p["id"]) == 1, "evidence preserved"
    assert (await H.call("POST", f"/sap/admin/payments/{p['id']}/confirm", sc["admin"], json={})).status_code == 409
    # an administrator decides, with a remark: here the money did arrive, so the payment is reinstated and still needs the explicit confirmation
    assert (await H.call("POST", f"/sap/admin/payments/{p['id']}/resolve-review", sc["admin"], json={"decision": "reinstate"})).status_code in (400, 422), "remark is mandatory"
    r = await H.call("POST", f"/sap/admin/payments/{p['id']}/resolve-review", sc["admin"], json={"decision": "reinstate", "remark": "funds confirmed in the bank statement"})
    assert r.status_code == 200 and r.json()["status"] == "gateway_verified", r.text
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0, "still not credited"
    r = await H.call("POST", f"/sap/admin/payments/{p['id']}/confirm", sc["admin"], json={})
    assert r.status_code == 200 and await status(p["id"]) == "confirmed"


async def t_polling_a_late_success_also_goes_to_review():
    sc = await payable("ex4")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success")
    await backdate(p["id"])
    r = await by_ref(sc, p)
    assert r.status_code == 200 and r.json()["status"] == "needs_review", r.text
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0


async def t_success_after_expiry_but_verified_before_cannot_be_confirmed():
    sc = await payable("ex5")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success")
    assert (await H.deliver(p["ref"])).json()["outcome"] == "verified"
    assert await status(p["id"]) == "gateway_verified"
    # an ordinary verified payment is fine; but one that was verified AFTER its deadline (defence in depth) is refused at confirmation
    await H.sql("update ams_sap_payments set expires_at = verified_at - interval '1 minute' where id = :p", p=p["id"])
    r = await H.call("POST", f"/sap/admin/payments/{p['id']}/confirm", sc["admin"], json={})
    assert r.status_code == 409 and "expiry" in r.text, r.text


async def t_initiate_resolves_a_stale_attempt_first():
    sc = await payable("ex6")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success")           # the student paid but nothing was processed yet, and the deadline passed
    await backdate(p["id"])
    r = await H.start_online(sc)                              # a new attempt must not hide a possibly-paid one
    assert r.status_code == 409, r.text
    assert await status(p["id"]) == "needs_review"


# ── H2: recovery ───────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_student_cancel_only_before_gateway_acknowledgement():
    sc = await payable("cn1")
    p = await online(sc)
    r = await H.call("POST", f"/sap/student/payments/{p['id']}/cancel", sc["token"])
    assert r.status_code == 200 and r.json()["status"] == "cancelled", r.text
    assert (await H.call("POST", f"/sap/student/payments/{p['id']}/cancel", sc["token"])).status_code == 409
    p2 = await online(sc)
    H.simulator().set_outcome(p2["ref"], "success")           # the gateway already has the money
    r = await H.call("POST", f"/sap/student/payments/{p2['id']}/cancel", sc["token"])
    assert r.status_code == 409, r.text
    assert await status(p2["id"]) == "gateway_verified", "the real outcome was applied instead of cancelling"
    other = await payable("cn1b")
    assert (await H.call("POST", f"/sap/student/payments/{p2['id']}/cancel", other["token"])).status_code == 404, "another student's payment"


async def t_admin_expire_and_cancel_need_a_remark_and_are_audited():
    sc = await payable("ad1")
    p = await online(sc)
    base = f"/sap/admin/payments/{p['id']}/close"
    assert (await H.call("POST", base, sc["admin"], json={"action": "expire", "remark": " "})).status_code in (400, 422)
    assert (await H.call("POST", base, sc["admin"], json={"action": "explode", "remark": "x"})).status_code in (400, 422)
    assert (await H.call("POST", base, sc["token"], json={"action": "expire", "remark": "x"})).status_code in (401, 403), "students cannot"
    r = await H.call("POST", base, sc["admin"], json={"action": "expire", "remark": "stuck at the gateway for two days"})
    assert r.status_code == 409 and "Finance" in r.text, "manually expiring an unresolved online payment needs Finance & Accounts' confirmation (Phase 4)"
    rid = await H.finance_request(sc, "expiry_confirmation", payment_id=p["id"], decision="approve")
    r = await H.call("POST", base, sc["admin"], json={"action": "expire", "remark": "stuck at the gateway for two days", "finance_request_id": rid})
    assert r.status_code == 200 and r.json()["status"] == "expired", r.text
    assert await H.scalar("select count(*) from ams_audit_logs where entity_id = :p and action = 'sap.payment.expire'", p=p["id"]) == 1
    p2 = await online(sc)                                      # slot released
    r = await H.call("POST", f"/sap/admin/payments/{p2['id']}/close", sc["admin"], json={"action": "cancel", "remark": "student asked at the counter"})
    assert r.status_code == 409 and "Finance" in r.text, "cancelling an unresolved online payment needs Finance & Accounts' confirmation too (AVFU)"
    rid2 = await H.finance_request(sc, "cancellation_confirmation", payment_id=p2["id"], decision="approve")
    r = await H.call("POST", f"/sap/admin/payments/{p2['id']}/close", sc["admin"], json={"action": "cancel", "remark": "student asked at the counter", "finance_request_id": rid2})
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    # a verified payment is never touched by this action
    p3 = await online(sc)
    H.simulator().set_outcome(p3["ref"], "success")
    assert (await H.deliver(p3["ref"])).json()["outcome"] == "verified"
    r = await H.call("POST", f"/sap/admin/payments/{p3['id']}/close", sc["admin"], json={"action": "cancel", "remark": "try"})
    assert r.status_code == 409 and await status(p3["id"]) == "gateway_verified", r.text


async def t_admin_close_never_discards_a_real_success():
    sc = await payable("ad2")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success")
    r = await H.call("POST", f"/sap/admin/payments/{p['id']}/close", sc["admin"], json={"action": "expire", "remark": "looks stuck"})
    assert r.status_code == 409, r.text
    assert await status(p["id"]) == "gateway_verified"


async def t_closing_an_admission_settles_expired_payments_first():
    sc = await payable("ad3")
    p = await online(sc)
    await backdate(p["id"])
    r = await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/cancel", sc["admin"], json={"remark": "withdrawn"})
    assert r.status_code == 200, r.text
    assert await status(p["id"]) == "expired"
    sc2 = await payable("ad3b")
    p2 = await online(sc2)
    H.simulator().set_outcome(p2["ref"], "success")
    await backdate(p2["id"])
    r = await H.call("POST", f"/sap/admin/admissions/{sc2['admission']}/cancel", sc2["admin"], json={"remark": "withdrawn"})
    assert r.status_code == 409, "a late success is under review; the administrator must resolve it first"
    assert await status(p2["id"]) == "needs_review"


# ── H2: the expiry sweep (worker body) ─────────────────────────────────────────────────────────────────────────────────

async def t_expiry_sweep_is_bounded_idempotent_and_selective():
    a, b, c = await payable("sw1"), await payable("sw2"), await payable("sw3")
    pa, pb, pc = await online(a), await online(b), await online(c)
    H.simulator().set_outcome(pb["ref"], "success")
    await backdate(pa["id"]); await backdate(pb["id"])                    # c is still within its window
    async with H.AsyncSessionLocal() as db:
        out = await expiry.sweep(db, 50)
    assert out.get("expired", 0) >= 1 and out.get("late_success_after_expiry", 0) >= 1, out
    assert await status(pa["id"]) == "expired" and await status(pb["id"]) == "needs_review" and await status(pc["id"]) == "initiated"
    async with H.AsyncSessionLocal() as db:
        again = await expiry.sweep(db, 50)
    assert not again.get("expired") and not again.get("late_success_after_expiry"), f"idempotent: {again}"
    n = await H.scalar("select count(*) from ams_sap_payment_status_history where payment_id = :p and to_status = 'expired'", p=pa["id"])
    assert n == 1
    # bounded: a batch limit of 1 resolves at most one payment per call
    d, e = await payable("sw4"), await payable("sw5")
    pd, pe = await online(d), await online(e)
    await backdate(pd["id"]); await backdate(pe["id"])
    async with H.AsyncSessionLocal() as db:
        ids = await expiry.due_payment_ids(db, 1)
    assert len(ids) == 1
    # a confirmed payment is never selected
    async with H.AsyncSessionLocal() as db:
        due = await expiry.due_payment_ids(db, 500)
    assert uuid.UUID(str(pc["id"])) not in due


async def t_concurrent_sweeps_do_not_double_process():
    sc = await payable("sw6")
    p = await online(sc)
    await backdate(p["id"])

    async def one():
        async with H.AsyncSessionLocal() as db:
            return await expiry.sweep(db, 50)
    await asyncio.gather(one(), one(), one())
    assert await status(p["id"]) == "expired"
    assert await H.scalar("select count(*) from ams_sap_payment_status_history where payment_id = :p and to_status = 'expired'", p=p["id"]) == 1


# ── H2: the two initiate_online races ──────────────────────────────────────────────────────────────────────────────────

async def t_concurrent_initiation_with_different_keys_creates_exactly_one_payment():
    sc = await payable("rc1")
    rs = await asyncio.gather(*[H.start_online(sc) for _ in range(8)])
    codes = sorted(r.status_code for r in rs)
    assert codes.count(201) == 1 and all(c in (201, 409) for c in codes), codes
    assert await H.scalar("select count(*) from ams_sap_payments where obligation_id = :o and status in ('created','initiated','pending')", o=sc["obligation"]) == 1


async def t_concurrent_initiation_with_the_same_key_is_idempotent():
    sc = await payable("rc2")
    key = uuid.uuid4().hex
    rs = await asyncio.gather(*[H.start_online(sc, key) for _ in range(8)])
    assert all(r.status_code in (200, 201) for r in rs), [r.status_code for r in rs]
    assert len({r.json()["id"] for r in rs}) == 1
    assert await H.scalar("select count(*) from ams_sap_payments where obligation_id = :o", o=sc["obligation"]) == 1


async def t_cancel_racing_the_gateway_step_never_resurrects_a_payment():
    """The payment is cancelled between 'payment row created' and 'checkout recorded': it must stay cancelled (no regression to initiated)."""
    sc = await payable("rc3")
    p = await online(sc)
    r1, r2 = await asyncio.gather(H.call("POST", f"/sap/student/payments/{p['id']}/cancel", sc["token"]), H.deliver(p["ref"], status="failed"))
    # exactly one coherent outcome: either the cancel won (cancelled; the late callback is ignored) or the gateway acknowledgement won
    # (pending; the cancel is refused with 409). Never both, never a resurrected or double-terminal payment.
    st = await status(p["id"])
    assert (r1.status_code == 200 and st == "cancelled") or (r1.status_code == 409 and st == "pending"), (r1.status_code, r1.text, st)
    h = await history(p["id"])
    assert h.count("cancelled") <= 1 and not ("cancelled" in h and "pending" in h[h.index("cancelled"):]), h


async def t_expiry_racing_a_callback_has_one_winner():
    sc = await payable("rc4")
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success")
    await backdate(p["id"])

    async def sweep():
        async with H.AsyncSessionLocal() as db:
            return await expiry.sweep(db, 50)
    await asyncio.gather(H.deliver(p["ref"]), sweep(), by_ref(sc, p))
    assert await status(p["id"]) == "needs_review"                       # never gateway_verified/confirmed after the deadline
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where payment_id = :p", p=p["id"]) == 0


# ── M3: callback ingestion ─────────────────────────────────────────────────────────────────────────────────────────────

async def t_rejected_callbacks_are_not_stored_and_are_rate_limited():
    before = await H.scalar("select count(*) from ams_sap_payment_events")
    saved = settings.SAP_PUBLIC_RATE_LIMIT_PER_MINUTE
    try:
        public_limiter.reset()
        settings.SAP_PUBLIC_RATE_LIMIT_PER_MINUTE = 5
        codes = [(await H.call("POST", "/sap/payments/callback/simulator", None, content=b"x" * 200, headers={"x-sim-signature": "bad"})).status_code for _ in range(12)]
        assert codes[:5] == [400] * 5 and all(c == 429 for c in codes[5:]), codes
        assert (await H.call("GET", "/sap/payments/return/simulator?ref=abc", None)).status_code in (303, 429)
    finally:
        settings.SAP_PUBLIC_RATE_LIMIT_PER_MINUTE = saved
        public_limiter.reset()
    assert await H.scalar("select count(*) from ams_sap_payment_events") == before, "rejected bodies must not be persisted"
    big = await H.call("POST", "/sap/payments/callback/simulator", None, content=b"x" * (settings.SAP_CALLBACK_MAX_BYTES + 1))
    assert big.status_code == 413


async def t_limiter_memory_is_bounded():
    from app.core.sap.ratelimit import SlidingWindowLimiter
    lim = SlidingWindowLimiter(max_keys=100)
    for i in range(1000):
        lim.allow(f"k{i}", 10)
    assert len(lim._hits) <= 101


# ── M6 / M1: stale-state revalidation at confirmation ──────────────────────────────────────────────────────────────────

async def paid(key) -> dict:
    sc = await payable(key)
    p = await online(sc)
    H.simulator().set_outcome(p["ref"], "success")
    assert (await H.deliver(p["ref"])).json()["outcome"] == "verified"
    assert (await H.call("POST", f"/sap/admin/payments/{p['id']}/confirm", sc["admin"], json={})).status_code == 200
    return sc


async def _confirm(sc):
    return await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/confirm", sc["admin"], json={})


async def t_confirmation_revalidates_student_state():
    # deactivated student
    sc = await paid("rv1")
    await H.sql("update ams_users set is_active = false where id = :u", u=str(sc["uid"]))
    r = await _confirm(sc)
    assert r.status_code == 409 and "no longer active" in r.text, r.text
    assert await H.scalar("select status from ams_sap_semester_admissions where id = :a", a=sc["admission"]) == "needs_review"
    assert await H.scalar("select status from ams_sap_payments where obligation_id = :o and status = 'confirmed' limit 1", o=sc["obligation"]) == "confirmed", "the payment is preserved"
    assert await H.scalar("select status from ams_sap_fee_obligations where id = :o", o=sc["obligation"]) == "paid"
    # AMS programme changed
    sc = await paid("rv2")
    await H.sql("update ams_users set program_id = :p where id = :u", p=str(H.W["prog_b"]), u=str(sc["uid"]))
    r = await _confirm(sc)
    assert r.status_code == 409 and "programme" in r.text, r.text
    assert await H.scalar("select count(*) from ams_sap_student_progression where student_id = :u and admission_id is not null", u=str(sc["uid"])) == 0
    # SAP profile moved to another batch
    sc = await paid("rv3")
    other = await H.scalar("select id::text from ams_sap_batches where id <> :b limit 1", b=str(sc["batch"]))
    assert other
    async with H.AsyncSessionLocal() as db:
        await db.execute(H.text("select set_config('sap.allow_profile_update', 'on', true)"))
        await db.execute(H.text("update ams_sap_student_profiles set batch_id = :b where student_id = :u"), {"b": other, "u": str(sc["uid"])})
        await db.commit()
    r = await _confirm(sc)
    assert r.status_code == 409 and "profile" in r.text, r.text


async def t_a_review_admission_can_be_confirmed_again_once_fixed():
    sc = await paid("rv4")
    await H.sql("update ams_users set is_active = false where id = :u", u=str(sc["uid"]))
    assert (await _confirm(sc)).status_code == 409
    await H.sql("update ams_users set is_active = true where id = :u", u=str(sc["uid"]))
    r = await _confirm(sc)
    assert r.status_code == 200 and r.json()["status"] == "completed", r.text


async def t_confirmation_refuses_a_backward_or_same_target():
    sc = await paid("bk1")
    a = await H.scalar("select id::text from ams_sap_semester_admissions where id = :a", a=sc["admission"])
    async with H.AsyncSessionLocal() as db:
        adm = await adm_svc.get(db, a)
        cur = SimpleNamespace(id=adm.from_progression_id, term_id=H.W["terms"][2])            # the student is (hypothetically) at term 3; target is term 2
        reason = await adm_svc.stale_state_reason(db, adm, cur)
        assert reason and "immediately after" in reason, reason
        same = SimpleNamespace(id=adm.from_progression_id, term_id=adm.target_term_id)
        assert "immediately after" in (await adm_svc.stale_state_reason(db, adm, same) or "")
        ok = SimpleNamespace(id=adm.from_progression_id, term_id=H.W["terms"][0])
        assert await adm_svc.stale_state_reason(db, adm, ok) is None
    # end to end: a window whose target is NOT after the student's current term is flagged to the administrator, and confirmation refuses it
    back = await H.scenario("bk2", target=0, eligible=False)
    cand = (await H.call("GET", f"/sap/admin/windows/{back['window']}/candidates", back["admin"])).json()
    assert any("target_term_not_next_term" in c["blocks"] for c in cand)
    # a student can not even APPLY to a window that is not for the next term (the confirmation-stage guard above is the second line of defence)
    await H.sql("insert into ams_sap_admission_eligibility (window_id, student_id, state, decided_by) values (:w, :u, 'eligible', :u)", w=back["window"], u=back["uid"])
    r = await H.call("POST", "/sap/student/admissions", back["token"], json={"window_id": back["window"]})
    assert r.status_code == 409 and "immediately after" in r.text, r.text
    assert await H.scalar("select count(*) from ams_sap_semester_admissions where window_id = :w", w=back["window"]) == 0
    assert await H.scalar("select count(*) from ams_sap_student_progression where student_id = :u and is_current and term_id = :t", u=str(back["uid"]), t=H.W["terms"][0]) == 1, "no demotion/promotion"


# ── H3: academic-calendar deletion guard ───────────────────────────────────────────────────────────────────────────────

async def _ams_super_admin_token() -> str:
    if "sup1" in H.U:
        return _SUP[0]
    uid = await H.mk_user("sup1", UserRole.SUPER_ADMIN)
    rt = uuid.uuid4()
    async with H.AsyncSessionLocal() as db:
        db.add(RefreshToken(id=rt, user_id=uid, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(), device_info="ZZTEST-sp2"))
        await db.commit()
    _SUP[0] = create_access_token(str(uid), {"sid": str(rt)})
    return _SUP[0]


_SUP: list = [None]


async def t_calendar_delete_is_blocked_by_sap_references():
    tok = await _ams_super_admin_token()
    sc = await payable("cal1")
    await H.sql("update ams_academic_calendars set status = 'draft' where id = :c", c=str(sc["cal"]))
    r = await H.call("DELETE", f"/academic/calendars/{sc['cal']}", tok)
    assert r.status_code == 409 and "SAP" in r.text, (r.status_code, r.text)
    assert await H.scalar("select count(*) from ams_academic_calendars where id = :c", c=str(sc["cal"])) == 1
    for tbl in ("ams_sap_batches", "ams_sap_admission_windows", "ams_sap_semester_admissions"):
        col = "admission_calendar_id" if tbl == "ams_sap_batches" else "calendar_id"
        assert await H.scalar(f"select count(*) from {tbl} where {col} = :c", c=str(sc["cal"])) >= 1, tbl
    # an unreferenced draft calendar can still be deleted (no regression for ordinary use)
    free = await H.new_calendar("free")
    await H.sql("update ams_academic_calendars set status = 'draft' where id = :c", c=str(free))
    r = await H.call("DELETE", f"/academic/calendars/{free}", tok)
    assert r.status_code == 204, (r.status_code, r.text)


async def t_calendar_delete_blocked_by_fee_structure_only():
    tok = await _ams_super_admin_token()
    cal = await H.new_calendar("feeonly")
    await H.sql("update ams_academic_calendars set status = 'draft' where id = :c", c=str(cal))
    r = await H.call("POST", "/sap/admin/fee-structures", await H.admin_token("adm1"), json={
        "programme_id": str(H.W["prog"]), "calendar_id": str(cal), "term_id": H.W["terms"][0], "lines": [{"component_id": H.W["component"], "amount": "1.00"}]})
    assert r.status_code == 201, r.text
    r = await H.call("DELETE", f"/academic/calendars/{cal}", tok)
    assert r.status_code == 409 and "fee structures" in r.text, (r.status_code, r.text)


# ── M4: harness refuses unsafe targets ─────────────────────────────────────────────────────────────────────────────────

async def t_harness_refuses_unsafe_targets():
    for bad in ("postgresql+asyncpg://u:p@localhost:5432/ams_db", "postgresql+asyncpg://u:p@localhost:5432/postgres",
                "postgresql+asyncpg://u:p@localhost:5432/ams_sap_test_", "postgresql+asyncpg://u:p@localhost:5432/other_db",
                "postgresql+asyncpg://u:p@db.example.com:5432/ams_sap_test_abc", "postgresql+asyncpg://u:p@10.1.2.3:5432/ams_sap_test_abc",
                "postgresql+asyncpg://u:p@localhost:5432/"):
        try:
            G.assert_safe_target(bad)
        except G.TargetRefused:
            continue
        raise AssertionError(f"the harness accepted an unsafe target: {bad}")
    assert G.assert_safe_target("postgresql+asyncpg://u:p@localhost:5432/ams_sap_test_abc123") == "ams_sap_test_abc123"
    assert G.assert_safe_target("postgresql+asyncpg://u:p@127.0.0.1:5432/ams_sap_test_abc123")
    try:
        G.assert_safe_template("postgresql+asyncpg://u:p@db.example.com:5432/ams_db")
    except G.TargetRefused:
        pass
    else:
        raise AssertionError("a remote template database was accepted")
    # THIS run really is on the disposable database, on loopback, with a development/test marker
    assert H.TEST_DB.startswith(G.TEST_DB_PREFIX) and await H.scalar("select current_database()") == H.TEST_DB
    assert await H.scalar("select host(inet_server_addr())") in ("127.0.0.1", "::1", None)
    assert await H.scalar("show session_replication_role") == "origin", "the harness must not disable FK/trigger enforcement"


# ── H1: programme-structure binding (LAST: it activates a second structure version, retiring the first) ──────────────

async def t_structure_binding_is_enforced_everywhere():
    a = await H.admin_token("adm1")
    # a student bound to structure v1, with a window (and application) opened while v1 is active
    ok = await payable("h1a")
    cal = await H.new_calendar("h1")
    stu = await H.mk_user("h1s", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    r = await H.call("POST", "/sap/admin/batches", a, json={"programme_id": str(H.W["prog"]), "admission_calendar_id": str(cal), "name": f"ZZT-{H.TAG}-h1"})
    batch = r.json()["id"]
    r = await H.call("POST", "/sap/admin/students/assignments/confirm", a, json={
        "items": [{"student_id": str(stu)}], "batch_id": batch, "structure_id": H.W["structure"], "term_id": H.W["terms"][0]})
    assert r.status_code == 200 and r.json()["ok_count"] == 1, r.text
    bound = await H.scalar("select structure_id::text from ams_sap_student_profiles where student_id = :u", u=str(stu))
    # v2: the active structure is superseded (retired); v1 students keep their binding
    r = await H.call("POST", f"/sap/admin/programme-structures/{H.W['structure']}/clone", a)
    assert r.status_code == 201, r.text
    v2 = r.json()["id"]
    r = await H.call("POST", f"/sap/admin/programme-structures/{v2}/activate", a)
    assert r.status_code == 200, r.text
    v2_terms = [t["id"] for t in r.json()["terms"]]
    assert await H.scalar("select status from ams_sap_programme_structures where id = :s", s=H.W["structure"]) == "retired"
    # the retired-structure student can still pay and be confirmed (binding is to THEIR structure)
    p = await online(ok)
    H.simulator().set_outcome(p["ref"], "success")
    assert (await H.deliver(p["ref"])).json()["outcome"] == "verified"
    assert (await H.call("POST", f"/sap/admin/payments/{p['id']}/confirm", ok["admin"], json={})).status_code == 200
    assert (await H.call("POST", f"/sap/admin/admissions/{ok['admission']}/confirm", ok["admin"], json={})).status_code == 200, "retired-structure students keep binding"
    r = await H.call("POST", "/sap/admin/windows", a, json={
        "name": "ZZTEST window v2", "college_id": str(H.W["college"]), "programme_id": str(H.W["prog"]), "calendar_id": str(cal),
        "batch_id": batch, "target_term_id": v2_terms[1]})
    assert r.status_code == 201, r.text
    win = r.json()["id"]
    assert (await H.call("POST", f"/sap/admin/windows/{win}/open", a)).status_code == 200
    # (1) eligibility refuses the mismatched student
    r = await H.call("POST", f"/sap/admin/windows/{win}/eligibility", a, json={"decisions": [{"student_id": str(stu), "state": "eligible"}]})
    assert r.status_code == 422 or r.json().get("ok_count") == 0, r.text
    # (2) candidates are flagged
    r = await H.call("GET", f"/sap/admin/windows/{win}/candidates", a)
    assert r.status_code == 200 and "structure_mismatch" in r.text, r.text
    # (3) bypass attempt: write the eligibility row straight into the database, then apply
    await H.sql("insert into ams_sap_admission_eligibility (window_id, student_id, state, decided_by) values (:w, :s, 'eligible', :a)",
                w=win, s=str(stu), a=str(H.U["adm1"]))
    tok = await H.student_token("h1s")
    r = await H.call("POST", "/sap/student/admissions", tok, json={"window_id": win})
    assert r.status_code in (409, 422), r.text
    assert await H.scalar("select count(*) from ams_sap_semester_admissions where student_id = :s and window_id = :w", s=str(stu), w=win) == 0
    # (4) the database guard on its own: an admission row whose target term belongs to another structure is refused
    prog_id = await H.scalar("select id from ams_sap_student_progression where student_id = :s and is_current", s=str(stu))
    await db_error("""insert into ams_sap_semester_admissions (student_id, window_id, target_term_id, calendar_id, from_progression_id, status)
                      values (:s, :w, :t, :c, :p, 'applied')""", "target term must belong to the student", s=str(stu), w=win, t=v2_terms[1], c=str(cal), p=str(prog_id))
    assert bound == H.W["structure"]


TESTS = [
    ("expiry configured and visible to the student", t_expiry_is_configured_and_visible),
    ("unresolved payment expires and releases the slot", t_unresolved_payment_expires_and_releases_the_slot),
    ("late success -> needs_review, never credited (callback)", t_late_success_goes_to_review_and_is_never_credited),
    ("late success -> needs_review (student poll)", t_polling_a_late_success_also_goes_to_review),
    ("payment verified after its deadline cannot be confirmed", t_success_after_expiry_but_verified_before_cannot_be_confirmed),
    ("starting a new payment resolves a stale attempt first", t_initiate_resolves_a_stale_attempt_first),
    ("student cancel only before gateway acknowledgement", t_student_cancel_only_before_gateway_acknowledgement),
    ("admin expire/cancel: remark, audit, slot released", t_admin_expire_and_cancel_need_a_remark_and_are_audited),
    ("admin close never discards a real success", t_admin_close_never_discards_a_real_success),
    ("closing an admission settles expired payments first", t_closing_an_admission_settles_expired_payments_first),
    ("expiry sweep: bounded, idempotent, selective", t_expiry_sweep_is_bounded_idempotent_and_selective),
    ("concurrent sweeps do not double-process", t_concurrent_sweeps_do_not_double_process),
    ("race: different idempotency keys -> exactly one payment", t_concurrent_initiation_with_different_keys_creates_exactly_one_payment),
    ("race: same idempotency key -> idempotent", t_concurrent_initiation_with_the_same_key_is_idempotent),
    ("race: cancel vs gateway outcome", t_cancel_racing_the_gateway_step_never_resurrects_a_payment),
    ("race: expiry vs callback vs poll has one winner", t_expiry_racing_a_callback_has_one_winner),
    ("rejected callbacks not stored; rate limited", t_rejected_callbacks_are_not_stored_and_are_rate_limited),
    ("rate limiter memory is bounded", t_limiter_memory_is_bounded),
    ("confirmation revalidates student state (M6)", t_confirmation_revalidates_student_state),
    ("a needs_review admission can be confirmed once fixed", t_a_review_admission_can_be_confirmed_again_once_fixed),
    ("confirmation refuses a backward/same target (M1)", t_confirmation_refuses_a_backward_or_same_target),
    ("calendar delete blocked by SAP references (H3)", t_calendar_delete_is_blocked_by_sap_references),
    ("calendar delete blocked by a fee structure alone", t_calendar_delete_blocked_by_fee_structure_only),
    ("harness refuses unsafe database targets (M4)", t_harness_refuses_unsafe_targets),
    ("structure binding enforced everywhere (H1)", t_structure_binding_is_enforced_everywhere),
]

if __name__ == "__main__":
    H.entry("SAP Phase 2 — corrections", TESTS)
