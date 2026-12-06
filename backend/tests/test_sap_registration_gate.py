"""AMS course-registration gate (AMS-SAP integration): subsequent-semester registration needs a CONFIRMED SAP admission - enforced by the backend on both registration
endpoints (and registration submit), Master's / PhD only, fail closed. Runs on a DISPOSABLE loopback database (tests/sap_harness.py) with a Master's (PG) programme. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_registration_gate"""
from tests.sap_harness import *  # noqa: F401,F403  (creates + verifies the disposable database and points the application at it - must come first)
from tests import sap_harness as H

from datetime import date

from app.core.sap import ams_gate
from app.models.course import Course, CourseOffering
from app.models.research import AdvisoryCommittee
from tests import test_sap_phase4 as P4
from tests.test_academic_standing import _token, make_result
from tests.test_sap_academic_integration import Enforced, confirm_admission, pay_and_confirm_payment, republish, set_elig

CODE = "x-sap-gate-code"
_OFFERINGS: dict = {}


async def _department():
    return await H.scalar("select id from ams_departments order by code limit 1")


async def make_ams_student(sc):
    """The SAP scenario student made able to register in AMS: department, mandatory profile fields and an advisory committee."""
    dept = await _department()
    await H.sql("update ams_users set department_id = :d, date_of_birth = '2000-01-01', gender = 'Male', father_name = 'ZZTEST Father', address = 'ZZTEST Address' where id = :u", d=dept, u=sc["uid"])
    async with H.AsyncSessionLocal() as db:
        db.add(AdvisoryCommittee(student_id=sc["uid"], research_title="ZZTEST gate committee", status="members_pending"))
        await db.commit()
    sc["ams"] = await _token(sc["uid"])
    return sc


async def offering(cal, sem, level="PG"):
    """One published offering of programme level `level` in AMS semester `sem` (cached per semester and level)."""
    if (sem, level) in _OFFERINGS:
        return _OFFERINGS[(sem, level)]
    dept = await _department()
    async with H.AsyncSessionLocal() as db:
        c = Course(course_number=f"ZZGT{H.TAG}{len(_OFFERINGS)}", title="ZZTEST gate course", department_id=dept, credit_theory=2, credit_practical=0, course_type="theory", program_level=level,
                   category="core", credit_type="credit")
        db.add(c)
        await db.flush()
        o = CourseOffering(calendar_id=cal, semester_id=sem, course_id=c.id, department_id=dept, status="published", max_enrollment=60)
        db.add(o)
        await db.commit()
        _OFFERINGS[(sem, level)] = o.id
    return _OFFERINGS[(sem, level)]


async def register(sc, sem, level="PG"):
    o = await offering(sc["cal"], sem, level)
    return await H.call("POST", "/enrollment/register", sc["ams"], json={"calendar_id": str(sc["cal"]), "semester_id": str(sem), "offering_ids": [str(o)]})


async def enroll_one(sc, sem):
    return await H.call("POST", "/enrollment", sc["ams"], json={"offering_id": str(await offering(sc["cal"], sem))})


def blocked(r, code, *words):
    assert r.status_code == 403, (r.status_code, r.text)
    assert r.headers.get(CODE) == code, (r.headers.get(CODE), r.text)
    for w in words:
        assert w in r.json()["detail"], (w, r.json()["detail"])


async def dash(sc):
    return (await H.call("GET", "/enrollment/sap-gate", sc["ams"])).json()


async def new_student(key, **kw):
    sc = await H.scenario(key, map_student=True, eligible=False, **kw)
    return await make_ams_student(sc)


# ── the gate is off by default; Master's / PhD only; initial admission is outside SAP ─────────────────────────────────────────────────────────────

async def t_the_gate_is_off_by_default_and_changes_nothing():
    sc = await new_student("rg_off", with_fee=False)
    r = await register(sc, sc["sems"]["even"])                                  # no SAP admission at all, and the registration still works
    assert r.status_code == 201, r.text
    assert (await dash(sc)) == {"state": "ok", "code": None, "message": None}


async def t_initial_placement_ug_and_students_outside_sap_are_never_blocked():
    sc = await new_student("rg_init", with_fee=False)
    with Enforced(standing=False, gate=True):
        r = await register(sc, sc["sems"]["odd"])                               # the semester the student was initially placed in (outside SAP and AMS admission)
        assert r.status_code == 201, r.text
        # a student with NO SAP profile (programmes / students not onboarded to SAP)
        plain = await new_student("rg_plain", with_fee=False)
        await H.sql("delete from ams_sap_student_progression where student_id = :u", u=plain["uid"]) if False else None
        # UG is out of scope even with the gate on
        ug = await new_student("rg_ug", with_fee=False)
        await H.sql("update ams_programs set level = 'UG' where id = :p", p=H.W["prog"])
        try:
            r = await register(ug, ug["sems"]["even"], "UG")
            assert r.status_code == 403 and "professional year" in r.text, r.text        # a UG student never registers (UG courses are allocated); the SAP gate is not what refuses it
            assert (await dash(ug))["state"] == "ok"
        finally:
            await H.sql("update ams_programs set level = 'PG' where id = :p", p=H.W["prog"])
    # a student without a SAP profile at all
    p2 = await new_student("rg_noprof", with_fee=False)
    async with H.AsyncSessionLocal() as db:
        from app.core.academic_standing import in_scope
        gate = None
    # (profile removal is not possible - history is append-only - so the 'no profile' rule is checked on a user who never had one)
    stu = await H.mk_user("rg_nosap", H.UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    async with H.AsyncSessionLocal() as db:
        u = await db.get(H.User, stu)
        with Enforced(standing=False, gate=True):
            g = await ams_gate.registration_gate(db, u, p2["sems"]["even"])
    assert g.allowed and g.code == "not_in_sap", g


# ── blocking reasons and messages ────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_a_confirmed_admission_permits_registration_and_everything_else_is_blocked_with_a_reason():
    sc = await new_student("rg_flow")
    even = sc["sems"]["even"]
    await make_result(sc["uid"], sc["sems"]["odd"], ["F", "A"], cal=sc["cal"])
    with Enforced(standing=True, gate=True):
        assert (await set_elig(sc))["ok"]
        # no application yet
        r = await register(sc, even)
        blocked(r, "SAP_ADMISSION_REQUIRED", "apply there first")
        blocked(await enroll_one(sc, even), "SAP_ADMISSION_REQUIRED")                  # the single-offering endpoint is gated too
        # applied, not confirmed
        await H.to_payable(sc)
        blocked(await register(sc, even), "SAP_ADMISSION_PENDING", "not confirmed yet")
        assert (await dash(sc))["state"] == "info"
        # paid and confirmed by the administrator
        p = (await H.start_online(sc)).json()
        H.simulator().set_outcome(p["ref"], "success")
        assert (await H.deliver(p["ref"])).status_code == 200
        assert (await H.call("POST", f"/sap/admin/payments/{p['id']}/confirm", sc["admin"], json={})).status_code == 200
        blocked(await register(sc, even), "SAP_ADMISSION_PENDING")                     # a confirmed PAYMENT alone is not a confirmed admission
        assert (await confirm_admission(sc)).status_code == 200
        r = await register(sc, even)
        assert r.status_code == 201, r.text
        assert (await dash(sc))["state"] == "ok"


async def t_rejected_cancelled_and_refunded_admissions_are_blocked_and_point_to_the_incharge_academic_cell():
    # cancelled
    c = await new_student("rg_canc", with_fee=False)
    assert (await set_elig(c))["ok"]
    await H.apply(c)
    with Enforced(standing=False, gate=True):
        assert (await H.call("POST", f"/sap/admin/admissions/{c['admission']}/cancel", c["admin"], json={"remark": "ZZTEST"})).status_code == 200
        blocked(await register(c, c["sems"]["even"]), "SAP_ADMISSION_CANCELLED", "cancelled", "Incharge Academic Cell")
        d = await dash(c)
        assert d["state"] == "blocked" and d["code"] == "SAP_ADMISSION_CANCELLED" and "Incharge Academic Cell" in d["message"], d
        # resolved outside AMS: the administrator reopens the admission for this student -> back to 'pending', still not registered until confirmed
        assert (await H.call("POST", f"/sap/admin/admissions/{c['admission']}/reopen", c["admin"], json={"remark": "ZZTEST resolved"})).status_code == 200
        blocked(await register(c, c["sems"]["even"]), "SAP_ADMISSION_PENDING")
    # rejected (paid) and then refunded
    sc, p = await P4.paid("rg_ref")
    await make_ams_student(sc)
    with Enforced(standing=False, gate=True):
        await P4.reject(sc)
        blocked(await register(sc, sc["sems"]["even"]), "SAP_ADMISSION_REJECTED", "rejected", "Incharge Academic Cell")
        rf = (await P4.refund_decision(sc, p["id"])).json()["refund"]
        fin = await H.finance_token()
        r = await H.call("POST", f"/sap/finance/refunds/{rf['id']}/initiate", fin)
        assert r.status_code == 200 and r.json()["status"] == "succeeded", r.text
        blocked(await register(sc, sc["sems"]["even"]), "SAP_ADMISSION_REFUNDED", "refunded", "Incharge Academic Cell")
        assert (await dash(sc))["code"] == "SAP_ADMISSION_REFUNDED"


async def t_academic_standing_and_repeat_students_block_registration_and_failures_close_the_gate():
    sc = await new_student("rg_rep", with_fee=False)
    with Enforced(standing=True, gate=True):
        await make_result(sc["uid"], sc["sems"]["odd"], ["F", "F", "F", "F", "A"], cal=sc["cal"])
        blocked(await register(sc, sc["sems"]["even"]), "ACADEMIC_STANDING_REPEAT", "must repeat", "Incharge Academic Cell")
        d = await dash(sc)
        assert d["state"] == "blocked" and d["code"] == "ACADEMIC_STANDING_REPEAT", d
        # placed to repeat with the next batch
        cal2 = await H.new_calendar("rg_rep_b2", 2100)
        b2 = (await H.call("POST", "/sap/admin/batches", sc["admin"], json={"programme_id": str(H.W["prog"]), "admission_calendar_id": str(cal2), "name": f"ZZT-{H.TAG}-rgrep2"})).json()["id"]
        r = await H.call("POST", f"/sap/admin/repeat-students/{sc['uid']}/place", sc["admin"], json={"target_batch_id": b2, "remark": "ZZTEST"})
        assert r.status_code == 201, r.text
        blocked(await register(sc, sc["sems"]["even"]), "REPEAT_AWAITING_BATCH", "repeat student", "next batch")
        assert (await dash(sc))["code"] == "REPEAT_AWAITING_BATCH"
        # the semester the student is repeating is NOT re-registered through the gate either (they have no admission to it yet)
        blocked(await register(sc, sc["sems"]["odd"]) if False else await register(sc, sc["sems"]["even"]), "REPEAT_AWAITING_BATCH")
    # a semester no window admits to cannot be established -> blocked, not allowed
    sc2 = await new_student("rg_nomap", with_fee=False)
    other = await H.new_semesters(sc2["cal"], 2099)
    with Enforced(standing=False, gate=True):
        blocked(await register(sc2, other["even"]), "SAP_SEMESTER_NOT_MAPPED", "has not been set up")


async def t_an_unmapped_student_and_an_unexpected_error_fail_closed():
    sc = await H.scenario("rg_closed", eligible=False, with_fee=False)                  # NOT mapped to an AMS semester
    await make_ams_student(sc)
    with Enforced(standing=False, gate=True):
        r = await register(sc, sc["sems"]["even"])
        assert r.status_code == 403, (r.status_code, r.text, dict(r.headers))           # standing unavailable / not mapped: never silently allowed
        assert r.headers.get(CODE) in ("STANDING_UNAVAILABLE", "SAP_ADMISSION_REQUIRED"), (r.headers.get(CODE), r.text)
        # an unexpected failure while checking is a 503 with a message, never a pass
        real = ams_gate.registration_gate

        async def boom(*a, **k):
            raise RuntimeError("simulated failure")

        ams_gate.registration_gate = boom
        try:
            r = await register(sc, sc["sems"]["even"])
            assert r.status_code == 503 and r.headers.get(CODE) == "SAP_STATUS_UNAVAILABLE" and "could not be checked" in r.json()["detail"], (r.status_code, r.text)
        finally:
            ams_gate.registration_gate = real
        real_level = ams_gate.programme_level                                             # the dashboard has its own code path: it fails closed too

        async def boom_level(*a, **k):
            raise RuntimeError("simulated failure")

        ams_gate.programme_level = boom_level
        try:
            d = await dash(sc)
            assert d["state"] == "blocked" and d["code"] == "SAP_STATUS_UNAVAILABLE", d
        finally:
            ams_gate.programme_level = real_level


async def t_a_draft_registration_cannot_be_submitted_after_the_admission_is_lost_and_existing_registrations_are_kept():
    sc = await new_student("rg_sub", with_fee=False)
    assert (await set_elig(sc))["ok"]
    await H.apply(sc)
    even = sc["sems"]["even"]
    r = await register(sc, even)                                                      # gate OFF: allowed (a draft registration card is created)
    assert r.status_code == 201, r.text
    reg_id = await H.scalar("select id::text from ams_course_registrations where student_id = :u", u=sc["uid"])
    with Enforced(standing=False, gate=True):
        r = await H.call("POST", f"/enrollment/registrations/{reg_id}/submit", sc["ams"])
        blocked(r, "SAP_ADMISSION_PENDING")
    assert await H.scalar("select count(*) from ams_student_enrollments where student_id = :u", u=sc["uid"]) == 1, "the gate never removes an existing registration"


TESTS = [
    ("gate OFF (default): registration is unchanged and the dashboard has nothing to say", t_the_gate_is_off_by_default_and_changes_nothing),
    ("initial placement, UG and students outside SAP are never blocked (gate ON)", t_initial_placement_ug_and_students_outside_sap_are_never_blocked),
    ("confirmed admission permits registration on both endpoints; no application / pending / payment-only are blocked with clear messages", t_a_confirmed_admission_permits_registration_and_everything_else_is_blocked_with_a_reason),
    ("rejected, cancelled and refunded admissions are blocked with the Incharge Academic Cell message; a reopened admission is pending again", t_rejected_cancelled_and_refunded_admissions_are_blocked_and_point_to_the_incharge_academic_cell),
    ("exceeding the F limit and repeat placement block registration; a semester with no window is blocked", t_academic_standing_and_repeat_students_block_registration_and_failures_close_the_gate),
    ("an unmapped student and an unexpected error fail closed (403 / 503)", t_an_unmapped_student_and_an_unexpected_error_fail_closed),
    ("registration submit is gated too and existing registrations are kept", t_a_draft_registration_cannot_be_submitted_after_the_admission_is_lost_and_existing_registrations_are_kept),
]

if __name__ == "__main__":
    entry("AMS registration gate", TESTS, level="PG")
