"""SAP Phase 2, slice 5 — FINAL admission confirmation and progression, rejection after payment, rollback, concurrency, database guards.

Run:  cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_admission_confirmation"""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
import asyncio

from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.sap import progression as progression_svc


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


async def paid(key, **kw) -> dict:
    """Clearance approved AND payment confirmed by an administrator (offline, one action) -> admission awaiting_confirmation."""
    sc = await H.scenario(key, **kw)
    await H.to_payable(sc)
    p = (await H.start_offline(sc)).json()
    assert (await H.call("POST", f"/sap/student/payments/{p['id']}/evidence", sc["token"], files=H.pdf_file("rcpt"))).status_code == 201
    r = await H.call("POST", f"/sap/admin/payments/{p['id']}/offline-review", sc["admin"], json={"decision": "confirm", "verified_against_records": True})
    assert r.status_code == 200, r.text
    sc["payment"] = p["id"]
    return sc


async def view(sc):
    return (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", sc["token"])).json()


async def confirm(sc, token=None):
    return await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/confirm", token or sc["admin"])


async def cur_term(sc):
    return await H.scalar("select t.sequence_no from ams_sap_student_progression p join ams_sap_programme_terms t on t.id = p.term_id where p.student_id = :u and p.is_current", u=str(sc["uid"]))


async def adm_progressions(sc):
    return await H.scalar("select count(*) from ams_sap_student_progression where student_id = :u and cause = 'admission'", u=str(sc["uid"]))


async def t_unpaid_admission_cannot_be_confirmed_and_payment_alone_does_not_complete():
    sc = await H.scenario("ac1")
    await H.to_payable(sc)
    r = await confirm(sc)
    assert r.status_code == 409 and "not awaiting confirmation" in r.text, r.text
    p = (await H.start_offline(sc)).json()
    assert (await confirm(sc)).status_code == 409, "an open, unconfirmed payment is not enough"
    assert (await H.call("POST", f"/sap/student/payments/{p['id']}/evidence", sc["token"], files=H.pdf_file("r"))).status_code == 201
    assert (await confirm(sc)).status_code == 409, "a receipt alone is not enough"
    await H.call("POST", f"/sap/admin/payments/{p['id']}/offline-review", sc["admin"], json={"decision": "confirm", "verified_against_records": True})
    v = await view(sc)
    assert v["status"] == "awaiting_confirmation" and v["obligation"]["status"] == "paid" and v["confirmed_at"] is None, "payment confirmation does NOT complete the admission"
    assert await cur_term(sc) == 1 and await adm_progressions(sc) == 0, "progression unchanged"
    q = (await H.call("GET", "/sap/admin/admissions?status=awaiting_confirmation", sc["admin"])).json()
    assert sc["admission"] in {i["id"] for i in q["items"]}, "it appears in the paid-admissions queue"


async def t_only_an_administrator_confirms_and_it_advances_progression_once():
    sc = await paid("ac2")
    before = await H.sql("select admission_year, academic_year_id, program_id from ams_users where id = :u", u=str(sc["uid"]))
    before = tuple(before.one())
    assert (await confirm(sc, sc["token"])).status_code == 403, "a student cannot confirm"
    assert (await H.call("POST", f"/sap/student/admissions/{sc['admission']}/confirm", sc["token"])).status_code in (404, 405)
    r = await confirm(sc)
    assert r.status_code == 200 and r.json() == {"admission_id": sc["admission"], "status": "completed", "already_confirmed": False}, r.text
    assert await cur_term(sc) == 2 and await adm_progressions(sc) == 1
    row = (await H.sql("select cause, admission_id::text, changed_by::text from ams_sap_student_progression where student_id = :u and is_current", u=str(sc["uid"]))).one()
    assert row[0] == "admission" and row[1] == sc["admission"] and row[2] == str(H.U["adm1"])
    v = await view(sc)
    assert v["status"] == "completed" and v["confirmed_at"]
    again = await confirm(sc)
    assert again.status_code == 200 and again.json()["already_confirmed"] is True
    assert await adm_progressions(sc) == 1 and await cur_term(sc) == 2, "idempotent: no second progression"
    assert await H.scalar("select count(*) from ams_audit_logs where action = 'sap.admission.confirm' and entity_id = :a", a=sc["admission"]) == 1
    assert await H.scalar("select count(*) from ams_email_outbox where recipient = :e", e=H.email("ac2")) == 1, "the student is notified through the outbox"
    # AMS data and course registrations are untouched
    after = tuple((await H.sql("select admission_year, academic_year_id, program_id from ams_users where id = :u", u=str(sc["uid"]))).one())
    assert after == before
    assert await H.scalar("select count(*) from ams_course_registrations where student_id = :u", u=str(sc["uid"])) == 0
    assert await H.scalar("select count(*) from ams_student_enrollments where student_id = :u", u=str(sc["uid"])) == 0
    # the completed admission is terminal
    await db_error("update ams_sap_semester_admissions set status = 'applied' where id = :a", "terminal admission status", a=sc["admission"])
    assert (await H.call("POST", "/sap/student/admissions", sc["token"], json={"window_id": sc["window"]})).status_code == 409
    assert (await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reject", sc["admin"], json={"remark": "x"})).status_code == 409


async def t_concurrent_confirmations_never_duplicate_progression():
    sc = await paid("ac3")
    rs = await asyncio.gather(*[confirm(sc) for _ in range(8)])
    assert all(r.status_code == 200 for r in rs), [r.text for r in rs]
    assert sorted(r.json()["already_confirmed"] for r in rs).count(False) == 1
    assert await adm_progressions(sc) == 1 and await cur_term(sc) == 2
    assert await H.scalar("select count(*) from ams_sap_student_progression where student_id = :u and is_current", u=str(sc["uid"])) == 1


async def t_confirmation_rechecks_everything_inside_the_transaction():
    # progression changed after the admission started -> needs_review, nothing advances
    sc = await paid("ac4")
    r = await H.call("POST", f"/sap/admin/students/{sc['uid']}/progression/correct", sc["admin"], json={"term_id": H.W["terms"][2], "reason": "moved by an administrator"})
    assert r.status_code == 200
    r = await confirm(sc)
    assert r.status_code == 409 and "needs manual review" in r.text, r.text
    assert (await view(sc))["status"] == "needs_review" and await cur_term(sc) == 3 and await adm_progressions(sc) == 0
    assert (await H.call("GET", "/sap/admin/admissions?status=needs_review", sc["admin"])).json()["total"] >= 1
    assert (await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reject", sc["admin"], json={"remark": "position changed"})).json()["status"] == "rejected"
    # eligibility withdrawn
    sc2 = await paid("ac4b")
    await H.sql("update ams_sap_admission_eligibility set state = 'ineligible', reason = 'x' where student_id = :u", u=str(sc2["uid"]))
    r = await confirm(sc2)
    assert r.status_code == 409 and "eligible" in r.text and await adm_progressions(sc2) == 0
    # clearance reopened after payment: no confirmation until re-approved
    sc3 = await paid("ac4c")
    assert (await H.call("POST", f"/sap/admin/clearance/{await H.case_id(sc3)}/reopen", sc3["admin"], json={"remark": "reopened"})).status_code == 200
    assert (await confirm(sc3)).status_code == 409 and await adm_progressions(sc3) == 0
    # the payment/amount check reads the confirmed payment for the FULL obligation
    sc4 = await paid("ac4d")
    assert (await H.scalar("select status from ams_sap_fee_obligations where admission_id = :a", a=sc4["admission"])) == "paid"


async def t_failure_rolls_back_all_admission_and_progression_changes():
    sc = await paid("ac5")
    real = progression_svc.change_progression

    async def boom(db, **kw):
        await real(db, **kw)                                  # the progression IS written inside the transaction ...
        raise RuntimeError("simulated failure after the progression was written")

    progression_svc.change_progression = boom
    try:
        try:
            await confirm(sc)
        except RuntimeError:
            pass
        else:
            raise AssertionError("the injected failure did not surface")
    finally:
        progression_svc.change_progression = real
    assert (await view(sc))["status"] == "awaiting_confirmation", "the admission did not change"
    assert await cur_term(sc) == 1 and await adm_progressions(sc) == 0, "... and was rolled back with everything else"
    assert await H.scalar("select count(*) from ams_sap_student_progression where student_id = :u and is_current", u=str(sc["uid"])) == 1
    assert await H.scalar("select count(*) from ams_email_outbox where recipient = :e", e=H.email("ac5")) == 0
    assert await H.scalar("select count(*) from ams_audit_logs where action = 'sap.admission.confirm' and entity_id = :a", a=sc["admission"]) == 0
    assert (await confirm(sc)).status_code == 200, "and a clean retry succeeds"
    assert await cur_term(sc) == 2


async def t_rejection_after_payment_preserves_the_financial_record():
    sc = await paid("ac6")
    for bad in (None, "", "  "):
        assert (await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reject", sc["admin"], json={"remark": bad})).status_code == 422
    assert (await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/cancel", sc["admin"], json={"remark": "x"})).status_code == 409, "a confirmed payment exists: reject instead"
    assert (await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reject", sc["token"], json={"remark": "x"})).status_code == 403
    r = await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reject", sc["admin"], json={"remark": "Seat withdrawn by the university."})
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    v = await view(sc)
    assert v["status"] == "rejected" and v["decision_remark"] == "Seat withdrawn by the university."
    assert v["obligation"]["status"] == "paid" and v["payments"][0]["status"] == "confirmed", "the confirmed payment and paid obligation are preserved"
    assert await H.scalar("select count(*) from ams_sap_payment_confirmations where obligation_id = :o", o=v["obligation"]["id"]) == 1
    assert await cur_term(sc) == 1 and await adm_progressions(sc) == 0
    assert (await confirm(sc)).status_code == 409
    assert (await H.call("POST", "/sap/student/admissions", sc["token"], json={"window_id": sc["window"]})).status_code == 409
    await db_error("update ams_sap_fee_obligations set status = 'cancelled' where id = :o", "invalid obligation status change", o=v["obligation"]["id"])
    assert await H.scalar("select count(*) from ams_audit_logs where action = 'sap.admission.reject' and entity_id = :a", a=sc["admission"]) == 1


async def t_closing_an_admission_with_unresolved_payments():
    sc = await H.scenario("ac7")
    await H.to_payable(sc)
    p = (await H.start_online(sc)).json()
    r = await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/cancel", sc["admin"], json={"remark": "x"})
    assert r.status_code == 409, "an online payment in flight must be resolved first"
    H.simulator().set_outcome(p["ref"], "failed")
    await H.deliver(p["ref"])
    sc2 = await H.scenario("ac7b")
    await H.to_payable(sc2)
    off = (await H.start_offline(sc2)).json()
    r = await H.call("POST", f"/sap/admin/admissions/{sc2['admission']}/cancel", sc2["admin"], json={"remark": "Student withdrew"})
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert await H.pay_status(sc2, off["id"]) == "cancelled", "a payment that never reached review is cancelled by the system"
    sc3 = await H.scenario("ac7c")
    await H.to_payable(sc3)
    off3 = (await H.start_offline(sc3)).json()
    await H.call("POST", f"/sap/student/payments/{off3['id']}/evidence", sc3["token"], files=H.pdf_file("r"))
    assert (await H.call("POST", f"/sap/admin/admissions/{sc3['admission']}/reject", sc3["admin"], json={"remark": "x"})).status_code == 409, "proof awaiting review must be decided first"


async def t_database_guards_on_completion():
    sc = await paid("ac8")
    a = sc["admission"]
    await db_error("update ams_sap_semester_admissions set status = 'completed' where id = :a", "confirming administrator", a=a)
    await db_error("update ams_sap_semester_admissions set student_id = :u where id = :a", "immutable", u=str(H.U["adm1"]), a=a)
    await db_error("delete from ams_sap_semester_admissions where id = :a", "cannot be deleted", a=a)
    # forged completion with a reopened clearance is still refused by the database
    await H.call("POST", f"/sap/admin/clearance/{await H.case_id(sc)}/reopen", sc["admin"], json={"remark": "r"})
    await H.sql("update ams_sap_semester_admissions set status = 'awaiting_confirmation' where id = :a", a=a)
    await db_error("""update ams_sap_semester_admissions set status = 'completed', confirmed_by = :u, completed_progression_id = from_progression_id where id = :a""",
                   "approved latest clearance", u=str(H.U["adm1"]), a=a)
    # forged completion with no paid obligation
    sc2 = await H.scenario("ac8b")
    await H.to_payable(sc2)
    await H.sql("update ams_sap_semester_admissions set status = 'awaiting_confirmation' where id = :a", a=sc2["admission"])
    await db_error("update ams_sap_semester_admissions set status = 'completed', confirmed_by = :u, completed_progression_id = from_progression_id where id = :a",
                   "paid obligation", u=str(H.U["adm1"]), a=sc2["admission"])


async def t_two_consecutive_semesters_advance_progression_with_history():
    sc = await paid("ac9")
    assert (await confirm(sc)).status_code == 200 and await cur_term(sc) == 2
    a = sc["admin"]
    r = await H.call("POST", "/sap/admin/windows", a, json={"name": "next", "college_id": str(H.W["college"]), "programme_id": str(H.W["prog"]), "calendar_id": str(sc["cal"]),
                                                          "batch_id": sc["batch"], "target_term_id": H.W["terms"][2]})
    assert r.status_code == 201, r.text
    w2 = r.json()["id"]
    await H.call("POST", f"/sap/admin/windows/{w2}/open", a)
    await H.call("POST", f"/sap/admin/windows/{w2}/eligibility", a, json={"decisions": [{"student_id": str(sc["uid"]), "state": "eligible"}]})
    fs = await H.call("POST", "/sap/admin/fee-structures", a, json={"programme_id": str(H.W["prog"]), "calendar_id": str(sc["cal"]), "term_id": H.W["terms"][2], "lines": [{"component_id": H.W["component"], "amount": "13000"}]})
    await H.call("POST", f"/sap/admin/fee-structures/{fs.json()['id']}/activate", a)
    sc2 = {**sc, "window": w2}
    await H.to_payable(sc2)
    assert (await view(sc2))["obligation"]["total"] == "13000.00"
    p = (await H.start_offline(sc2)).json()
    await H.call("POST", f"/sap/student/payments/{p['id']}/evidence", sc2["token"], files=H.pdf_file("r2"))
    await H.call("POST", f"/sap/admin/payments/{p['id']}/offline-review", a, json={"decision": "confirm", "verified_against_records": True})
    assert (await confirm(sc2)).status_code == 200
    assert await cur_term(sc) == 3 and await adm_progressions(sc) == 2
    hist = (await H.call("GET", f"/sap/admin/students/{sc['uid']}", a)).json()["progression_history"]
    assert [h["cause"] for h in hist] == ["admin_assign", "admission", "admission"] and [h["is_current"] for h in hist] == [False, False, True]
    assert len({h["admission_id"] for h in hist if h["admission_id"]}) == 2


TESTS = [
    ("unpaid cannot be confirmed; payment confirmation alone does not complete", t_unpaid_admission_cannot_be_confirmed_and_payment_alone_does_not_complete),
    ("only an administrator confirms; progression advances once; AMS data untouched", t_only_an_administrator_confirms_and_it_advances_progression_once),
    ("concurrent confirmations never duplicate progression", t_concurrent_confirmations_never_duplicate_progression),
    ("confirmation re-checks position, eligibility and clearance in the transaction", t_confirmation_rechecks_everything_inside_the_transaction),
    ("a failure rolls back every admission and progression change", t_failure_rolls_back_all_admission_and_progression_changes),
    ("rejection after payment preserves the confirmed payment", t_rejection_after_payment_preserves_the_financial_record),
    ("closing an admission with unresolved payments", t_closing_an_admission_with_unresolved_payments),
    ("database guards on completion", t_database_guards_on_completion),
    ("two consecutive semesters advance progression with history", t_two_consecutive_semesters_advance_progression_with_history),
]

if __name__ == "__main__":
    entry("SAP admission confirmation", TESTS)
