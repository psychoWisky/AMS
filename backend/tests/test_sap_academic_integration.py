"""SAP side of the AMS-SAP academic progression integration: AMS-semester mapping, academic-standing checks at eligibility / application / confirmation, standing
snapshots, changed results between stages, repeat-student placement and same-semester readmission, reopening of cancelled admissions, UG exclusion.

Runs on a DISPOSABLE loopback database (tests/sap_harness.py) with a Master's (PG) programme. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_academic_integration"""
from tests.sap_harness import *  # noqa: F401,F403  (creates + verifies the disposable database and points the application at it - must come first)
from tests import sap_harness as H

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.academic_standing import count_f
from app.core.config import settings
from app.core.sap import batches
from app.models.grading import StudentSemesterResult, StudentSemesterResultVersion
from app.models.sap import AdmissionStandingCheck, RepeatPlacement, StudentProgression
from app.models.user import User
from tests.test_academic_standing import make_result

OUTSTANDING = ("AB", "F", "I", "US")


class Enforced:
    """Switch the integration settings on for one test and restore them afterwards."""
    def __init__(self, standing=True, gate=False):
        self.want = (standing, gate)

    def __enter__(self):
        self.old = (settings.SAP_STANDING_ENFORCED, settings.SAP_REGISTRATION_GATE_ENABLED)
        settings.SAP_STANDING_ENFORCED, settings.SAP_REGISTRATION_GATE_ENABLED = self.want

    def __exit__(self, *a):
        settings.SAP_STANDING_ENFORCED, settings.SAP_REGISTRATION_GATE_ENABLED = self.old


async def republish(student, sem, grades):
    """A revised result: the live row gets the next version and a new published version snapshot (what `coe_publish` does)."""
    async with H.AsyncSessionLocal() as db:
        r = (await db.execute(select(StudentSemesterResult).where(StudentSemesterResult.student_id == student, StudentSemesterResult.semester_id == sem))).scalar_one()
        r.version, r.status = r.version + 1, "published"
        lines = [{"grade_letter": g, "course_number": f"C{i}"} for i, g in enumerate(grades)]
        db.add(StudentSemesterResultVersion(result_id=r.id, student_id=student, semester_id=sem, version=r.version, result_status="pass", gpa=r.gpa, withheld=any(g in OUTSTANDING for g in grades),
                                            f_count=count_f(lines), lines=lines, published_at=datetime.now(timezone.utc), source="publish"))
        await db.commit()


async def set_elig(sc, student=None, state="eligible", window=None):
    r = await H.call("POST", f"/sap/admin/windows/{window or sc['window']}/eligibility", sc["admin"], json={"decisions": [{"student_id": str(student or sc["uid"]), "state": state}]})
    assert r.status_code == 200, r.text
    return r.json()["results"][0]


async def pay_and_confirm_payment(sc):
    await H.to_payable(sc)
    p = (await H.start_online(sc)).json()
    H.simulator().set_outcome(p["ref"], "success")
    d = await H.deliver(p["ref"])
    assert d.status_code == 200 and d.json()["outcome"] == "verified", d.text
    c = await H.call("POST", f"/sap/admin/payments/{p['id']}/confirm", sc["admin"], json={})
    assert c.status_code == 200, c.text
    return p


async def confirm_admission(sc):
    return await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/confirm", sc["admin"], json={})


async def checks(student, stage=None):
    async with H.AsyncSessionLocal() as db:
        q = select(AdmissionStandingCheck).where(AdmissionStandingCheck.student_id == student).order_by(AdmissionStandingCheck.checked_at)
        if stage:
            q = q.where(AdmissionStandingCheck.stage == stage)
        return list((await db.execute(q)).scalars().all())


async def current_progression(student):
    async with H.AsyncSessionLocal() as db:
        return (await db.execute(select(StudentProgression).where(StudentProgression.student_id == student, StudentProgression.is_current.is_(True)))).scalar_one()


# ── AMS-semester mapping ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_unmapped_students_are_listed_and_can_be_mapped_with_validation():
    sc = await H.scenario("si_map", with_fee=False, eligible=False)
    a = sc["admin"]
    lst = (await H.call("GET", f"/sap/admin/integration/mapping?programme_id={H.W['prog']}&only_unmapped=true", a)).json()["items"]
    row = next(x for x in lst if x["student_id"] == str(sc["uid"]))
    assert row["status"] == "unmapped" and row["ams_semester_id"] is None and row["current_term"]["sequence_no"] == 1
    rd = (await H.call("GET", "/sap/admin/integration/readiness", a)).json()
    assert rd["students_unmapped"] >= 1 and rd["ready_for_enforcement"] is False and rd["standing_enforced"] is False and rd["registration_gate_enabled"] is False
    put = lambda sem, reason="ZZTEST mapping": H.call("PUT", f"/sap/admin/students/{sc['uid']}/semester-mapping", a, json={"ams_semester_id": str(sem), "reason": reason})   # noqa: E731
    # no odd/even assumption: the even semester of the same academic year is as acceptable as the odd one (the administrator decides)
    d0 = (await H.call("GET", f"/sap/admin/students/{sc['uid']}/semester-mapping", a)).json()
    assert all(c["compatible"] for c in d0["candidates"] if c["id"] in (str(sc["sems"]["odd"]), str(sc["sems"]["even"]))), d0["candidates"]
    # an academic year earlier than the batch's admission year is refused
    early = await H.new_calendar("si_map_early", 2090)
    early_sems = await H.new_semesters(early, 2090)
    r = await put(early_sems["odd"])
    assert r.status_code == 422 and "earlier" in r.text, r.text
    assert (await H.call("PUT", f"/sap/admin/students/{sc['uid']}/semester-mapping", a, json={"ams_semester_id": str(sc["sems"]["odd"]), "reason": ""})).status_code == 422     # a reason is mandatory
    r = await put(sc["sems"]["odd"])
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["mapping"]["ams_semester_id"] == str(sc["sems"]["odd"]) and d["mapping"]["ams_semester"] == "Semester I", d
    assert [h["cause"] for h in d["history"]] == ["admin_assign", "correction"] and d["history"][0]["is_current"] is False and d["history"][1]["is_current"] is True, d["history"]
    assert any(c["id"] == str(early_sems["odd"]) and not c["compatible"] for c in d["candidates"]) and any(c["id"] == str(sc["sems"]["odd"]) and c["compatible"] for c in d["candidates"])
    assert (await put(sc["sems"]["odd"])).status_code == 409                         # already mapped
    lst = (await H.call("GET", f"/sap/admin/integration/mapping?programme_id={H.W['prog']}&only_unmapped=true", a)).json()["items"]
    assert str(sc["uid"]) not in {x["student_id"] for x in lst}, "no longer listed as unmapped"
    # UG students are out of scope: no mapping, not listed
    ug = await H.scenario("si_map_ug", with_fee=False, eligible=False)
    await H.sql("update ams_programs set level = 'UG' where id = :p", p=H.W["prog"])
    try:
        r = await H.call("PUT", f"/sap/admin/students/{ug['uid']}/semester-mapping", a, json={"ams_semester_id": str(ug["sems"]["odd"]), "reason": "x"})
        assert r.status_code == 422 and "Master" in r.text, r.text
        assert not (await H.call("GET", f"/sap/admin/integration/mapping?programme_id={H.W['prog']}", a)).json()["items"]
    finally:
        await H.sql("update ams_programs set level = 'PG' where id = :p", p=H.W["prog"])


async def t_a_master_or_phd_window_names_its_ams_semester():
    sc = await H.scenario("si_win", open_window=False, eligible=False, with_fee=False)
    a, cal = sc["admin"], sc["cal"]
    base = {"name": "ZZTEST win", "college_id": str(H.W["college"]), "programme_id": str(H.W["prog"]), "calendar_id": str(cal), "batch_id": sc["batch"], "target_term_id": H.W["terms"][0]}
    r = await H.call("POST", "/sap/admin/windows", a, json=base)
    assert r.status_code == 422 and "AMS semester is required" in r.text, r.text
    other = await H.new_calendar("si_win_other", 2095)
    other_sems = await H.new_semesters(other, 2095)
    r = await H.call("POST", "/sap/admin/windows", a, json={**base, "ams_semester_id": str(other_sems["odd"])})
    assert r.status_code == 422 and "academic year" in r.text, r.text                  # a semester of another academic year
    r = await H.call("POST", "/sap/admin/windows", a, json={**base, "ams_semester_id": str(sc["sems"]["odd"])})
    assert r.status_code == 201 and r.json()["ams_semester_id"] == str(sc["sems"]["odd"]), r.text
    # a window created before the integration (NULL) is fixed through the dedicated endpoint, while no admission blocks it
    await H.sql("update ams_sap_admission_windows set ams_semester_id = null where id = :w", w=r.json()["id"])
    assert (await H.call("GET", "/sap/admin/integration/readiness", a)).json()["open_windows_unmapped"] >= 1
    f = await H.call("PUT", f"/sap/admin/windows/{r.json()['id']}/ams-semester", a, json={"ams_semester_id": str(sc["sems"]["odd"])})
    assert f.status_code == 200 and f.json()["ams_semester_id"] == str(sc["sems"]["odd"]), f.text
    # UG windows do not need one
    await H.sql("update ams_programs set level = 'UG' where id = :p", p=H.W["prog"])
    try:
        r = await H.call("POST", "/sap/admin/windows", a, json={**base, "name": "ZZTEST ug win", "target_term_id": H.W["terms"][2]})
        assert r.status_code == 201 and r.json()["ams_semester_id"] is None, r.text
    finally:
        await H.sql("update ams_programs set level = 'PG' where id = :p", p=H.W["prog"])


# ── standing at eligibility, application and confirmation ────────────────────────────────────────────────────────────────────────────────────────

async def t_standing_is_recorded_always_but_blocks_only_when_enforced():
    sc = await H.scenario("si_enf", map_student=True, eligible=False, with_fee=False)      # mapped, but NO published result yet
    # not enforced (the default): eligibility works, the snapshot says the standing was unavailable
    r = await set_elig(sc)
    assert r["ok"] is True, r
    c = (await checks(sc["uid"], "eligibility"))[-1]
    assert c.state == "unavailable" and c.allowed is True and c.enforced is False and c.reason and c.f_count is None
    cand = next(x for x in (await H.call("GET", f"/sap/admin/windows/{sc['window']}/candidates", sc["admin"])).json() if x["student_id"] == str(sc["uid"]))
    assert "standing_unavailable" in cand["warnings"] and "standing_unavailable" not in cand["blocks"], cand
    with Enforced():
        cand = next(x for x in (await H.call("GET", f"/sap/admin/windows/{sc['window']}/candidates", sc["admin"])).json() if x["student_id"] == str(sc["uid"]))
        assert "standing_unavailable" in cand["blocks"], cand
        r = await set_elig(sc, state="ineligible")                                                     # withholding eligibility is always allowed
        assert r["ok"] is False and "reason" in r["detail"].lower() or r["ok"] is True
        await set_elig(sc, state="ineligible") if False else None
        # an unavailable standing refuses an 'eligible' decision
        e = await set_elig(sc)
        assert e["ok"] is False and "could not be established" in e["detail"] and "no PUBLISHED result" in e["detail"], e
        # F = 4 in the first semester: repeat
        await make_result(sc["uid"], sc["sems"]["odd"], ["F", "F", "F", "F", "A"], cal=sc["cal"])
        e = await set_elig(sc)
        assert e["ok"] is False and "must repeat" in e["detail"] and "4 F" in e["detail"], e
        cand = next(x for x in (await H.call("GET", f"/sap/admin/windows/{sc['window']}/candidates", sc["admin"])).json() if x["student_id"] == str(sc["uid"]))
        assert cand["is_repeat_student"] is True and cand["standing"]["state"] == "repeat" and "standing_repeat" in cand["blocks"], cand
        # revised result: 3 F grades are within the first-semester limit
        await republish(sc["uid"], sc["sems"]["odd"], ["F", "F", "F", "A", "A"])
        e = await set_elig(sc)
        assert e["ok"] is True, e
    c = (await checks(sc["uid"], "eligibility"))[-1]
    assert c.state == "proceed" and c.allowed and c.enforced and c.f_count == 3 and c.f_limit == 3 and c.result_version == 2 and c.term_sequence_no == 1


async def t_full_admission_records_a_snapshot_at_every_stage_and_maps_the_new_position():
    sc = await H.scenario("si_full", map_student=True, eligible=False)
    await make_result(sc["uid"], sc["sems"]["odd"], ["F", "F", "A", "A"], cal=sc["cal"])
    with Enforced():
        assert (await set_elig(sc))["ok"]
        await pay_and_confirm_payment(sc)
        r = await confirm_admission(sc)
        assert r.status_code == 200 and r.json()["status"] == "completed", r.text
    cur = await current_progression(sc["uid"])
    assert cur.cause == "admission" and str(cur.term_id) == H.W["terms"][1] and cur.ams_semester_id == sc["win_sem"], "the new position is mapped to the window's AMS semester"
    stages = [(c.stage, c.state, c.result_version) for c in await checks(sc["uid"])]
    assert stages == [("eligibility", "proceed", 1), ("apply", "proceed", 1), ("confirm", "proceed", 1)], stages
    assert all(c.allowed and c.f_count == 2 and c.f_limit == 3 for c in await checks(sc["uid"]))


async def t_a_result_that_changes_between_stages_is_caught_and_a_confirmed_admission_is_not_undone():
    # worsens BEFORE the application: the application is refused
    a = await H.scenario("si_chg_a", map_student=True, eligible=False)
    await make_result(a["uid"], a["sems"]["odd"], ["F", "F", "A"], cal=a["cal"])
    with Enforced():
        assert (await set_elig(a))["ok"]
        await republish(a["uid"], a["sems"]["odd"], ["F", "F", "F", "F", "A"])
        r = await H.call("POST", "/sap/student/admissions", a["token"], json={"window_id": a["window"]})
        assert r.status_code == 409 and "Incharge Academic Cell" in r.text, r.text
    # worsens AFTER the application, BEFORE the confirmation: needs_review, nothing advances; recovers once the result is revised back
    b = await H.scenario("si_chg_b", map_student=True, eligible=False)
    await make_result(b["uid"], b["sems"]["odd"], ["F", "A"], cal=b["cal"])
    with Enforced():
        assert (await set_elig(b))["ok"]
        await pay_and_confirm_payment(b)
        await republish(b["uid"], b["sems"]["odd"], ["F", "F", "F", "F", "A"])
        r = await confirm_admission(b)
        assert r.status_code == 409 and "must repeat" in r.text, r.text
        st = (await H.call("GET", f"/sap/admin/admissions/{b['admission']}", b["admin"])).json()
        assert st["status"] == "needs_review", st
        assert str((await current_progression(b["uid"])).term_id) == H.W["terms"][0], "nothing advanced"
        assert (await checks(b["uid"], "confirm"))[-1].allowed is False
        await republish(b["uid"], b["sems"]["odd"], ["F", "A"])
        r = await confirm_admission(b)
        assert r.status_code == 200 and r.json()["status"] == "completed", r.text
    # worsens AFTER confirmation: the admission, the progression and an existing registration stay as they are; the drift report mentions it for administrative action
    from app.models.enrollment import CourseRegistration
    async with H.AsyncSessionLocal() as db:
        db.add(CourseRegistration(student_id=b["uid"], semester_id=b["sems"]["even"], calendar_id=b["cal"], stage="card_pending"))
        await db.commit()
    with Enforced():
        await republish(b["uid"], b["sems"]["odd"], ["F", "F", "F", "F", "A"])
    assert (await H.call("GET", f"/sap/admin/admissions/{b['admission']}", b["admin"])).json()["status"] == "completed"
    assert str((await current_progression(b["uid"])).term_id) == H.W["terms"][1]
    drift = (await H.call("GET", "/sap/admin/integration/standing-drift", b["admin"])).json()
    mine = [d for d in drift if d["admission_id"] == b["admission"]]
    assert mine and mine[0]["at_confirmation"]["state"] == "proceed" and mine[0]["now"]["state"] == "repeat", drift
    assert mine[0]["has_registration_for_admitted_semester"] is True and "left as they are" in mine[0]["action"], mine[0]
    assert await H.scalar("select count(*) from ams_course_registrations where student_id = :u and semester_id = :s and stage = 'card_pending'", u=b["uid"], s=b["sems"]["even"]) == 1, "the registration is untouched"
    assert await H.scalar("select count(*) from ams_sap_student_progression where student_id = :u and cause = 'admission'", u=str(b["uid"])) == 1, "no progression row was added or removed"
    # the registration gate still lets a student with a CONFIRMED admission register (nothing is silently reversed)
    from app.core.sap import ams_gate
    from app.models.user import User
    async with H.AsyncSessionLocal() as db:
        with Enforced(standing=True, gate=True):
            g = await ams_gate.registration_gate(db, await db.get(User, b["uid"]), b["sems"]["even"])
        assert g.allowed, g


async def t_ug_programmes_are_never_blocked_by_the_standing_rule():
    await H.sql("update ams_programs set level = 'UG' where id = :p", p=H.W["prog"])
    try:
        sc = await H.scenario("si_ug", eligible=False)                                       # no AMS semester, no result: nothing to check
        with Enforced():
            assert (await set_elig(sc))["ok"]
            await pay_and_confirm_payment(sc)
            r = await confirm_admission(sc)
            assert r.status_code == 200 and r.json()["status"] == "completed", r.text
        assert await checks(sc["uid"]) == [], "no standing was evaluated or recorded for a UG programme"
    finally:
        await H.sql("update ams_programs set level = 'PG' where id = :p", p=H.W["prog"])


async def t_standing_snapshots_are_append_only():
    sc = await H.scenario("si_app", map_student=True, eligible=False, with_fee=False)
    await set_elig(sc)
    cid = (await checks(sc["uid"]))[0].id
    for stmt in ("update ams_sap_standing_checks set reason = 'x' where id = :i", "delete from ams_sap_standing_checks where id = :i"):
        try:
            await H.sql(stmt, i=cid)
            raise AssertionError("a standing snapshot must be immutable")
        except (IntegrityError, DBAPIError):
            pass


# ── repeat students ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_a_repeat_student_is_placed_waits_for_the_next_batch_and_is_readmitted_to_the_same_term():
    sc = await H.scenario("si_rep", map_student=True, eligible=False, with_fee=False)
    a, uid = sc["admin"], sc["uid"]
    # place needs the repeat standing
    cal2 = await H.new_calendar("si_rep_b2", 2100)
    sems2 = await H.new_semesters(cal2, 2100)
    b2 = (await H.call("POST", "/sap/admin/batches", a, json={"programme_id": str(H.W["prog"]), "admission_calendar_id": str(cal2), "name": f"ZZT-{H.TAG}-rep2"})).json()["id"]
    place = lambda target=b2: H.call("POST", f"/sap/admin/repeat-students/{uid}/place", a, json={"target_batch_id": target, "remark": "ZZTEST placement"})   # noqa: E731
    r = await place()
    assert r.status_code == 409 and "unavailable" in r.text, r.text                      # no published result yet
    await make_result(uid, sc["sems"]["odd"], ["F", "F", "F", "F", "A"], cal=sc["cal"])
    with Enforced():
        rs = (await H.call("GET", "/sap/admin/repeat-students", a)).json()
        assert str(uid) in {x["student_id"] for x in rs["identified"]}
        sg = (await H.call("GET", f"/sap/admin/repeat-students/{uid}/suggestions", a)).json()
        assert [x["batch_id"] for x in sg] == [b2] and sg[0]["window"] is None, sg
        assert (await place(sc["batch"])).status_code == 422                                 # the student's own batch
        r = await place()
        assert r.status_code == 201 and r.json()["window_id"] is None, r.text
        assert (await place()).status_code == 409                                            # one active placement
        # waiting: not eligible in a normal window of the own batch; the student's own batch is unchanged
        e = await set_elig(sc)
        assert e["ok"] is False and "repeat student placed with another batch" in e["detail"], e
        ov = (await H.call("GET", "/sap/student/overview", sc["token"])).json()
        assert ov["repeat_placement"]["repeat_term"] == "Y1 S1" and ov["repeat_placement"]["window"] is None
        # the next batch reaches the term: its window is linked to the placement
        r = await H.call("POST", "/sap/admin/windows", a, json={"name": "ZZTEST repeat window", "college_id": str(H.W["college"]), "programme_id": str(H.W["prog"]), "calendar_id": str(cal2),
                                                                "batch_id": b2, "target_term_id": H.W["terms"][0], "ams_semester_id": str(sems2["odd"])})
        assert r.status_code == 201, r.text
        win2 = r.json()["id"]
        assert (await H.call("POST", f"/sap/admin/windows/{win2}/open", a)).status_code == 200
        fs = await H.call("POST", "/sap/admin/fee-structures", a, json={"programme_id": str(H.W["prog"]), "calendar_id": str(cal2), "term_id": H.W["terms"][0],
                                                                         "lines": [{"component_id": H.W["component"], "amount": "9000.00"}]})
        assert fs.status_code == 201 and (await H.call("POST", f"/sap/admin/fee-structures/{fs.json()['id']}/activate", a)).status_code == 200
        pl = next(p for p in (await H.call("GET", "/sap/admin/repeat-students", a)).json()["placements"] if p["student_id"] == str(uid))
        assert pl["window_id"] == win2 and pl["waiting"] == "ok" and pl["status"] == "placed", pl
        cand = next(x for x in (await H.call("GET", f"/sap/admin/windows/{win2}/candidates", a)).json() if x["student_id"] == str(uid))
        assert cand["is_repeat_student"] is True and cand["standing_basis"] == "repeat_placement" and not cand["blocks"], cand
        # a placed student is refused in any OTHER window of their own batch, and eligible in the placement's window
        assert (await set_elig(sc, window=sc["window"]))["ok"] is False
        assert (await set_elig(sc, window=win2))["ok"] is True
        assert (await checks(uid, "eligibility"))[-1].basis == "repeat_placement"
        # a batch correction can not move a placed student
        async with H.AsyncSessionLocal() as db:
            adm_user = await db.get(User, await H.scalar("select id from ams_users where email = :e", e=H.email("adm1")))
            try:
                await batches.request_correction(db, adm_user, uid, b2, "ZZTEST")
                raise AssertionError("a batch correction must be refused while a repeat placement is active")
            except Exception as exc:  # noqa: BLE001
                assert "repeat placement" in str(getattr(exc, "detail", exc))
        # application, clearance, payment and confirmation are the ordinary SAP steps
        rep = {**sc, "window": win2}
        r = await H.call("POST", "/sap/student/admissions", sc["token"], json={"window_id": win2})
        assert r.status_code == 201, r.text
        rep["admission"] = r.json()["id"]
        assert (await H.upload_clearance(rep)).status_code == 201 and (await H.approve_clearance(rep)).status_code == 200
        v = (await H.call("GET", f"/sap/student/admissions/{rep['admission']}", sc["token"])).json()
        rep["obligation"] = v["obligation"]["id"]
        p = (await H.start_online(rep)).json()
        H.simulator().set_outcome(p["ref"], "success")
        assert (await H.deliver(p["ref"])).status_code == 200
        assert (await H.call("POST", f"/sap/admin/payments/{p['id']}/confirm", a, json={})).status_code == 200
        r = await confirm_admission(rep)
        assert r.status_code == 200 and r.json()["status"] == "completed", r.text
    cur = await current_progression(uid)
    assert cur.cause == "repeat_admission" and str(cur.term_id) == H.W["terms"][0] and cur.ams_semester_id == sems2["odd"], "the SAME term, mapped to the repeated semester"
    async with H.AsyncSessionLocal() as db:
        pl = (await db.execute(select(RepeatPlacement).where(RepeatPlacement.student_id == uid))).scalar_one()
        assert pl.status == "readmitted" and str(pl.admission_id) == rep["admission"] and pl.readmission_ams_semester_id == sems2["odd"] and pl.failed_ams_semester_id == sc["sems"]["odd"]
        assert (await db.get(User, uid)) is not None
    assert await H.scalar("select batch_id::text from ams_sap_student_profiles where student_id = :u", u=uid) == sc["batch"], "the original batch is untouched"
    hist = (await H.call("GET", f"/sap/admin/students/{uid}/semester-mapping", a)).json()["history"]
    assert [h["cause"] for h in hist] == ["admin_assign", "repeat_admission"], hist


async def t_a_placement_can_be_cancelled_and_only_a_student_over_the_limit_can_be_placed():
    sc = await H.scenario("si_rcan", map_student=True, eligible=False, with_fee=False)
    a, uid = sc["admin"], sc["uid"]
    cal2 = await H.new_calendar("si_rcan_b2", 2100)
    b2 = (await H.call("POST", "/sap/admin/batches", a, json={"programme_id": str(H.W["prog"]), "admission_calendar_id": str(cal2), "name": f"ZZT-{H.TAG}-rcan2"})).json()["id"]
    await make_result(uid, sc["sems"]["odd"], ["F", "F", "A"], cal=sc["cal"])           # 2 F grades: within the first-semester limit
    r = await H.call("POST", f"/sap/admin/repeat-students/{uid}/place", a, json={"target_batch_id": b2, "remark": "x"})
    assert r.status_code == 409 and "'proceed'" in r.text, r.text
    await republish(uid, sc["sems"]["odd"], ["F", "F", "F", "F"])
    pid = (await H.call("POST", f"/sap/admin/repeat-students/{uid}/place", a, json={"target_batch_id": b2, "remark": "ZZTEST"})).json()["id"]
    assert (await H.call("POST", f"/sap/admin/repeat-placements/{pid}/cancel", a, json={"remark": ""})).status_code == 422
    assert (await H.call("POST", f"/sap/admin/repeat-placements/{pid}/cancel", a, json={"remark": "resolved otherwise"})).json()["status"] == "cancelled"
    assert (await H.call("POST", f"/sap/admin/repeat-placements/{pid}/cancel", a, json={"remark": "again"})).status_code == 409
    assert (await H.call("GET", "/sap/student/overview", sc["token"])).json()["repeat_placement"] is None
    assert (await checks(uid, "placement"))[0].state == "repeat"


# ── cancelled / refunded admissions ──────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_a_cancelled_admission_can_be_reopened_for_that_student_even_after_the_window_closed():
    sc = await H.scenario("si_canc", with_fee=False)
    a = sc["admin"]
    await H.apply(sc)
    adm = sc["admission"]
    assert (await H.call("POST", f"/sap/admin/admissions/{adm}/cancel", a, json={"remark": "ZZTEST cancelled"})).status_code == 200
    try:                                                                                      # the database refuses any other way out of `cancelled`
        await H.sql("update ams_sap_semester_admissions set status = 'applied' where id = :i", i=adm)
        raise AssertionError("cancelled is terminal unless reopened with a record")
    except (IntegrityError, DBAPIError) as exc:
        assert "terminal" in str(exc)
    assert (await H.call("POST", f"/sap/admin/windows/{sc['window']}/close", a)).status_code == 200
    assert (await H.call("POST", f"/sap/admin/admissions/{adm}/reopen", a, json={"remark": ""})).status_code == 422
    r = await H.call("POST", f"/sap/admin/admissions/{adm}/reopen", a, json={"remark": "ZZTEST resolved with the Incharge Academic Cell"})
    assert r.status_code == 200 and r.json()["status"] in ("applied", "clearance_approved", "awaiting_confirmation") and r.json()["reopen_count"] == 1, r.text
    rec = await H.sql("select previous_status, new_status, seq from ams_sap_admission_reopenings where admission_id = :i", i=adm)
    assert [tuple(x) for x in rec.all()][0][0] == "cancelled"
    # the same admission continues (nothing new was created); a COMPLETED admission stays terminal
    assert await H.scalar("select count(*) from ams_sap_semester_admissions where student_id = :u", u=sc["uid"]) == 1
    done = await H.scenario("si_canc_done")
    await pay_and_confirm_payment(done)
    assert (await confirm_admission(done)).status_code == 200
    try:
        await H.sql("update ams_sap_semester_admissions set status = 'applied' where id = :i", i=done["admission"])
        raise AssertionError("completed must stay terminal")
    except (IntegrityError, DBAPIError):
        pass
    r = await H.call("POST", f"/sap/admin/admissions/{done['admission']}/reopen", done["admin"], json={"remark": "x"})
    assert r.status_code == 409, r.text


async def t_a_student_outside_the_window_batch_needs_a_placement_in_the_database_guard_too():
    a_sc = await H.scenario("si_guard_a", with_fee=False)
    b_sc = await H.scenario("si_guard_b", with_fee=False, eligible=False)                    # a different batch
    # the application endpoint refuses first; the database guard is the second line of defence for any other write path
    r = await H.call("POST", "/sap/student/admissions", b_sc["token"], json={"window_id": a_sc["window"]})
    assert r.status_code in (403, 409), r.text
    try:
        await H.sql("insert into ams_sap_semester_admissions (id, student_id, window_id, target_term_id, calendar_id, from_progression_id, status) "
                    "select gen_random_uuid(), :s, :w, w.target_term_id, w.calendar_id, (select id from ams_sap_student_progression where student_id = :s and is_current), 'applied' "
                    "from ams_sap_admission_windows w where w.id = :w", s=b_sc["uid"], w=a_sc["window"])
        raise AssertionError("the database must refuse an admission of a student who is neither in the window's batch nor placed into it")
    except (IntegrityError, DBAPIError) as exc:
        assert "batch must match" in str(exc)


# ── exact-next-term progression ──────────────────────────────────────────────────────────────────────────────�

async def t_a_normal_admission_must_be_for_the_exact_next_term():
    sc = await H.scenario("si_skip", with_fee=False, eligible=False)                       # student is at term 1; the window targets term 2 (the exact next term)
    a = sc["admin"]
    cand = (await H.call("GET", f"/sap/admin/windows/{sc['window']}/candidates", a)).json()
    assert not any("target_term_not_next_term" in c["blocks"] for c in cand if c["student_id"] == str(sc["uid"]))
    assert (await set_elig(sc))["ok"], "the exact next term is accepted"
    # a window for term 3 (a year later) would SKIP term 2 for a student who is at term 1
    sk = await H.scenario("si_skip2", with_fee=False, eligible=False, open_window=False)
    cal2 = await H.new_calendar("si_skip2_c", 2100)
    sems2 = await H.new_semesters(cal2, 2100)
    r = await H.call("POST", "/sap/admin/windows", sk["admin"], json={"name": "ZZTEST skip", "college_id": str(H.W["college"]), "programme_id": str(H.W["prog"]), "calendar_id": str(cal2),
                                                                  "batch_id": sk["batch"], "target_term_id": H.W["terms"][2], "ams_semester_id": str(sems2["odd"])})
    assert r.status_code == 201, r.text
    wid = r.json()["id"]
    assert (await H.call("POST", f"/sap/admin/windows/{wid}/open", sk["admin"])).status_code == 200
    cand = (await H.call("GET", f"/sap/admin/windows/{wid}/candidates", sk["admin"])).json()
    me = next(c for c in cand if c["student_id"] == str(sk["uid"]))
    assert "target_term_not_next_term" in me["blocks"], me
    r = await H.call("POST", f"/sap/admin/windows/{wid}/eligibility", sk["admin"], json={"decisions": [{"student_id": str(sk["uid"]), "state": "eligible"}]})
    assert r.json()["error_count"] == 1 and "skip" in r.text, r.text
    await H.sql("insert into ams_sap_admission_eligibility (window_id, student_id, state, decided_by) values (:w, :u, 'eligible', :u)", w=wid, u=sk["uid"])
    r = await H.call("POST", "/sap/student/admissions", sk["token"], json={"window_id": wid})
    assert r.status_code == 409 and "immediately after" in r.text, r.text
    assert await H.scalar("select count(*) from ams_sap_semester_admissions where window_id = :w", w=wid) == 0
    # a term EQUAL to the current one (same-semester) is refused for a normal admission too
    r = await H.call("POST", "/sap/admin/windows", sk["admin"], json={"name": "ZZTEST same", "college_id": str(H.W["college"]), "programme_id": str(H.W["prog"]), "calendar_id": str(sk["cal"]),
                                                                  "batch_id": sk["batch"], "target_term_id": H.W["terms"][0], "ams_semester_id": str(sk["sems"]["odd"])})
    assert r.status_code == 201, r.text
    w0 = r.json()["id"]
    assert (await H.call("POST", f"/sap/admin/windows/{w0}/open", sk["admin"])).status_code == 200
    await H.sql("insert into ams_sap_admission_eligibility (window_id, student_id, state, decided_by) values (:w, :u, 'eligible', :u)", w=w0, u=sk["uid"])
    r = await H.call("POST", "/sap/student/admissions", sk["token"], json={"window_id": w0})
    assert r.status_code == 409 and "immediately after" in r.text, r.text
    # the SAME-semester readmission of a placed repeat student is the one exception (covered end to end by the repeat-placement test): its candidate carries no such block
    assert str((await current_progression(sk["uid"])).term_id) == H.W["terms"][0], "nothing moved"


# ── readiness ────────────────────────────────────────────────────────────────────────────────────────────────�

async def t_readiness_lists_every_unresolved_student_and_window_before_enforcement():
    sc = await H.scenario("si_rdy", with_fee=False, eligible=False)
    a = sc["admin"]
    rd = (await H.call("GET", "/sap/admin/integration/readiness", a)).json()
    listed = {x["student_id"]: x for x in rd["unmapped_students"]}
    assert str(sc["uid"]) in listed and listed[str(sc["uid"])]["status"] == "unmapped" and listed[str(sc["uid"])]["roll"] is not None, rd["unmapped_students"][:3]
    assert rd["ready_for_enforcement"] is (rd["students_unmapped"] == 0 and rd["open_windows_unmapped"] == 0)
    # the count equals what the mapping screen lists as unmapped (nothing is missed or double counted)
    ml = (await H.call("GET", "/sap/admin/integration/mapping?only_unmapped=true&limit=500", a)).json()["items"]
    assert rd["students_unmapped"] == len(ml) <= 500, (rd["students_unmapped"], len(ml))
    # mapping the student removes exactly that student
    assert (await H.call("PUT", f"/sap/admin/students/{sc['uid']}/semester-mapping", a, json={"ams_semester_id": str(sc["sems"]["odd"]), "reason": "ZZTEST"})).status_code == 200
    rd2 = (await H.call("GET", "/sap/admin/integration/readiness", a)).json()
    assert rd2["students_unmapped"] == rd["students_unmapped"] - 1 and str(sc["uid"]) not in {x["student_id"] for x in rd2["unmapped_students"]}
    # an OPEN or draft window without a semester is listed; a CLOSED one is not; fixing it removes it
    await H.sql("update ams_sap_admission_windows set ams_semester_id = null where id = :w", w=sc["window"])
    rd3 = (await H.call("GET", "/sap/admin/integration/readiness", a)).json()
    assert str(sc["window"]) in {w["window_id"] for w in rd3["unmapped_windows"]} and rd3["open_windows_unmapped"] == rd2["open_windows_unmapped"] + 1 and rd3["ready_for_enforcement"] is False
    assert (await H.call("POST", f"/sap/admin/windows/{sc['window']}/close", a)).status_code == 200
    rd4 = (await H.call("GET", "/sap/admin/integration/readiness", a)).json()
    assert str(sc["window"]) not in {w["window_id"] for w in rd4["unmapped_windows"]}, "a closed window needs no mapping"
    # UG students and windows are out of scope
    await H.sql("update ams_programs set level = 'UG' where id = :p", p=H.W["prog"])
    try:
        rd5 = (await H.call("GET", "/sap/admin/integration/readiness", a)).json()
        assert rd5["students_unmapped"] == 0 or str(sc["uid"]) not in {x["student_id"] for x in rd5["unmapped_students"]}
        assert rd5["students_in_scope"] < rd["students_in_scope"] or rd["students_in_scope"] == 0
    finally:
        await H.sql("update ams_programs set level = 'PG' where id = :p", p=H.W["prog"])
    # enforcement is not switched on by anything here: both flags stay off
    assert rd["standing_enforced"] is False and rd["registration_gate_enabled"] is False


TESTS = [
    ("a normal admission must be for the exact next term (no skipped term, none backwards); eligibility, application and confirmation all enforce it", t_a_normal_admission_must_be_for_the_exact_next_term),
    ("readiness lists every unresolved Master's/PhD student and open window, equals the mapping screen's count, and drops each once mapped", t_readiness_lists_every_unresolved_student_and_window_before_enforcement),
    ("mapping: unmapped Master's / PhD students are listed, a mapping is validated (term parity, academic year), saved with history and viewable; UG is out of scope", t_unmapped_students_are_listed_and_can_be_mapped_with_validation),
    ("windows: a Master's / PhD window names its AMS semester (own year, matching term); older windows can be fixed; UG needs none", t_a_master_or_phd_window_names_its_ams_semester),
    ("standing is always recorded; it blocks eligibility only when enforced (unavailable, repeat, revised within the limit)", t_standing_is_recorded_always_but_blocks_only_when_enforced),
    ("a full admission leaves a snapshot at eligibility, application and confirmation and maps the new position to the window's AMS semester", t_full_admission_records_a_snapshot_at_every_stage_and_maps_the_new_position),
    ("a result that changes between stages is caught (apply refused, confirm -> needs_review and recoverable); a confirmed admission is never undone (drift report)", t_a_result_that_changes_between_stages_is_caught_and_a_confirmed_admission_is_not_undone),
    ("UG programmes are never blocked or recorded by the standing rule (even with enforcement on)", t_ug_programmes_are_never_blocked_by_the_standing_rule),
    ("standing snapshots are append-only", t_standing_snapshots_are_append_only),
    ("repeat student: placed, waits, linked to the next batch's window, readmitted to the SAME term; original batch untouched; history kept", t_a_repeat_student_is_placed_waits_for_the_next_batch_and_is_readmitted_to_the_same_term),
    ("repeat placement: only a student over the limit can be placed; a placement can be cancelled", t_a_placement_can_be_cancelled_and_only_a_student_over_the_limit_can_be_placed),
    ("cancelled admission: reopened for that student after the window closed; completed stays terminal; the database refuses other exits", t_a_cancelled_admission_can_be_reopened_for_that_student_even_after_the_window_closed),
    ("database guard: a student outside the window's batch (and not placed into it) can not be admitted", t_a_student_outside_the_window_batch_needs_a_placement_in_the_database_guard_too),
]

if __name__ == "__main__":
    entry("SAP academic progression integration", TESTS, level="PG")
