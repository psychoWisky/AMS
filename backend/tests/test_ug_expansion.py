"""UG expansion end to end over HTTP on a DISPOSABLE loopback database (tests/sap_harness.py): mandatory moderation (committee, Professor 1 -> Professor 2 -> Dean,
publication blocked until then), grace (one course, one component, cap, absent excluded, F -> pass, idempotent recompile, originals unchanged, limit, non-credit refused),
UG non-credit S / US and the NCC exception, whole-year repeat limits and Super Admin overrides, the VCC internship (eligibility, S / US, one additional year, the second US
left unresolved, no duplicates), college-based UG students and HOD visibility, and PG/PhD isolation. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.run_on_disposable tests.test_ug_expansion"""
from tests import test_ug_workflow as T      # builds / reuses the disposable database and the UG world helpers (must come first)
from tests import test_ug_academic_rules as A
from tests import sap_harness as H

from decimal import Decimal as D

from app.core.config import settings
from app.models.course import Course
from app.models.user import College, CollegeProgram, UserRole

W, api, uid = T.W, T.api, T.uid
CAL: dict = {}
PASS = dict(att=90, it=(30, 30, 0), pr=(20, 20), th=(60, 60))                 # theory 20 + 24 = 44
F295 = dict(att=90, it=(30, 30, 0), pr=(20, 20), th=(23.75, 23.75))  # theory 20 + 9.5 = 29.5 / 60: F
T58 = dict(att=90, it=(30, 30, 0), pr=(20, 20), th=(100, 90))                  # theory 58 / 60
ABS = dict(att=90, absent="unauthorized")                                      # F, absent: never graced
FAILTH = dict(att=90, it=(10, 10, 10), pr=(20, 20), th=(10, 10))               # theory F


async def mk_course(key, *, credit_type="credit", ncc=False, th=2, pr=1, level="UG"):
    async with H.AsyncSessionLocal() as db:
        c = Course(course_number=f"ZZX{H.TAG}{key}", title=f"ZZTEST expansion {key}", department_id=W["d1"], credit_theory=th, credit_practical=pr, course_type="both",
                   program_level=level, category="core", credit_type=credit_type, is_ncc=ncc)
        db.add(c)
        await db.commit()
        W["course"][key] = c.id


def su_entry(k, g):
    """S / US: present with 90% attendance; P: 50% attendance; AB / F: absent (authorised / unauthorised)."""
    base = {"student_id": uid(k)}
    if g in ("S", "US"):
        return {**base, "attendance_percent": 90, "su_grade": g}
    if g == "P":
        return {**base, "attendance_percent": 50, "su_grade": "S"}      # a stray S is ignored: P needs no S / US
    return {**base, "is_absent": True, "absent_type": "authorized" if g == "AB" else "unauthorized"}


async def run_su(off, grades: dict, *, gtype="new"):
    """A UG non-credit S / US gradesheet: create -> S / US -> submit -> HOD -> Incharge -> CoE (no theory papers)."""
    r = await api("POST", "/grading/sheets", "fac1", json={"offering_id": W["off"][off], "gradesheet_type": gtype})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    d = await T.sheet_detail(sid, "fac1")
    assert d["grading_mode"] == "su" and not d["permissions"]["can_enter_theory"], d.get("grading_mode")
    assert (await api("PUT", f"/grading/sheets/{sid}/entries", "fac1", json={"entries": [{"student_id": uid(k), "su_grade": "I"} for k in grades]})).status_code == 400   # UG: S / US only
    assert (await api("PUT", f"/grading/sheets/{sid}/entries", "fac1", json={"entries": [su_entry(k, g) for k, g in grades.items()]})).status_code == 200
    assert (await api("POST", f"/grading/sheets/{sid}/submit", "fac1")).status_code == 200
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "hod1")).status_code == 200
    assert (await api("POST", f"/grading/sheets/{sid}/approve", "incv")).status_code == 200
    r = await api("POST", f"/grading/sheets/{sid}/approve", "coe")
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text
    return sid


async def status_of(sheet, student):
    return await H.scalar("select o.status from ams_ug_entry_outcomes o join ams_grade_entries e on e.id = o.entry_id where e.sheet_id = :s and e.student_id = :u", s=sheet, u=W["u"][student])


def by_student(out):
    return {c["student_id"]: c for c in out["compiled"]}


async def result(rid, who="coe"):
    return (await api("GET", f"/ug/results/{rid}", who)).json()


def line(res, key):
    return next(c for c in res["courses"] if c["course_number"].endswith(key))


# ── world ───────────────────────────────────────────────────────────────────────

async def t_world():
    await T.t_a_world()
    settings.UG_NONCREDIT_ENABLED = True
    CAL[1], CAL[2] = W["cal"], await H.new_calendar("ugx2", 2101)
    for k in ("mA", "mB"):
        await mk_course(k)
    await mk_course("nc", credit_type="non_credit", th=1, pr=0)
    await mk_course("ncc", credit_type="non_credit", ncc=True, th=1, pr=0)
    for k in ("m1", "m2", "m3", "m4"):
        await T.mk(k, UserRole.STUDENT, W["d1"], W["pa"])
        assert (await api("PUT", f"/ug/students/{uid(k)}/professional-year", "adm", json={"professional_year": 1})).status_code == 200
    for k in ("mA", "mB", "nc", "ncc"):
        assert (await A.mk_off(f"{k}@1", CAL[1], k, 1))["eligible"] == 4


async def t_su_attendance_and_absence_status():
    from types import SimpleNamespace as N
    from app.core import ug as ugc
    e = lambda att, ab=False, gl=None: N(attendance_percent=att, is_absent=ab, grade_letter=gl)
    assert ugc.su_status(e(None)) == "pending" and ugc.su_status(e(90)) == "pending"                 # attendance and S / US both needed
    assert ugc.su_status(e(90, gl="S")) == "S" and ugc.su_status(e(90, gl="US")) == "US"
    assert ugc.su_status(e(60, gl="S")) == "P" and ugc.su_status(e(10)) == "P"                       # 60% or below is P, no S / US
    assert ugc.su_status(e(None, True, "AB")) == "AB" and ugc.su_status(e(None, True)) == "F"        # authorised / unauthorised absence
    assert ugc.su_status(e(90, True, "AB")) == "AB" and ugc.su_status(e(90, True, None)) == "F"


async def t_ncc_is_ug_only_and_years_1_to_3():
    body = {"course_number": f"ZZX{H.TAG}bad", "title": "ZZTEST bad ncc", "department_id": str(W["d1"]), "credit_theory": 1, "credit_practical": 0, "program_level": "PG",
            "credit_type": "non_credit", "is_ncc": True}
    assert (await api("POST", "/courses", "adm", json=body)).status_code == 422                                   # NCC is a UG non-credit course only
    assert (await api("POST", "/courses", "adm", json={**body, "program_level": "UG", "credit_type": "credit"})).status_code == 422
    base = {"calendar_id": str(CAL[1]), "course_id": str(W["course"]["ncc"]), "department_id": str(W["d1"]), "ug_program_id": str(W["pa"]), "faculty_ids": [uid("fac1")], "leader_id": uid("fac1")}
    r = await api("POST", "/courses/offerings", "hod1", json={**base, "professional_year": 4})
    assert r.status_code == 400 and "NCC" in r.text, r.text                                                      # never in the 4th Professional
    r = await api("POST", "/courses/offerings", "hod1", json={**{k: v for k, v in base.items() if k != "ug_program_id"}, "semester_id": None})
    assert r.status_code == 400                                                                                  # a UG course needs a UG programme + year


async def t_gradesheets_moderation_is_mandatory_and_grace_flow():
    W["sA"] = await A.run_sheet("mA@1", {"m1": F295, "m2": T58, "m3": ABS, "m4": PASS})
    await A.run_sheet("mB@1", {k: PASS for k in ("m1", "m2", "m3", "m4")})
    W["sNC"] = await run_su("nc@1", {"m1": "S", "m2": "US", "m3": "S", "m4": "S"})
    W["sNCC"] = await run_su("ncc@1", {"m1": "US", "m2": "S", "m3": "S", "m4": "S"})
    assert (await status_of(W["sNC"], "m2"), await status_of(W["sNCC"], "m1"), await status_of(W["sA"], "m1")) == ("US", "US", "F")
    out = by_student(await A.compile_(("m1", "m2", "m3", "m4"), CAL[1], 1))
    W["res"] = {k: out[uid(k)]["result_id"] for k in ("m1", "m2", "m3", "m4")}
    assert {k: out[uid(k)]["outcome"] for k in W["res"]} == {"m1": "withheld", "m2": "withheld", "m3": "withheld", "m4": "pass"}
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": list(W["res"].values())})
    assert not r.json()["published"] and all("forwarded" in e["detail"] for e in r.json()["errors"]), r.text           # the CoE must forward the batch first
    for step, who, extra in (("forward", "coe", {}), ("decide", "incv", {"decision": "moderation"})):             # the Incharge Academic Cell (UG) sends it to moderation
        assert (await api("POST", f"/ug/batch-review/{step}", who, json={"calendar_id": str(CAL[1]), "program_id": str(W["pa"]), "professional_year": 1, "college_id": str(W["ug_college"]), **extra})).status_code == 200
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": list(W["res"].values())})
    assert not r.json()["published"] and all("Moderation is pending" in e["detail"] for e in r.json()["errors"]), r.text

    # committee: the Dean must exist; members are chosen by the UG Incharge; the same person cannot hold both seats
    body = {"calendar_id": str(CAL[1]), "program_id": str(W["pa"]), "professional_year": 1, "college_id": str(W["ug_college"])}
    assert (await api("POST", "/ug/moderation/committees", "incv", json=body)).status_code == 409                # no Dean yet
    await T.dean_of(W["pa"])
    assert (await api("POST", "/ug/moderation/committees", "hod1", json=body)).status_code == 403
    assert (await api("POST", "/ug/moderation/committees", "incf", json=body)).status_code == 404                # Fishery Incharge: out of scope
    r = await api("POST", "/ug/moderation/committees", "incv", json=body)
    assert r.status_code == 201, r.text
    cid = W["cid"] = r.json()["id"]
    assert (await api("POST", "/ug/moderation/committees", "coe", json=body)).status_code == 403                 # the CoE does not form committees
    assert (await api("POST", "/ug/moderation/committees", "incv", json=body)).status_code == 409                # one committee per batch
    assert (await api("PUT", f"/ug/moderation/committees/{cid}/members", "coe", json={"seat": 1, "faculty_id": uid("fac2")})).status_code == 403
    assert (await api("PUT", f"/ug/moderation/committees/{cid}/members", "incv", json={"seat": 1, "faculty_id": uid("fac2")})).status_code == 200
    assert (await api("PUT", f"/ug/moderation/committees/{cid}/members", "incv", json={"seat": 2, "faculty_id": uid("fac2")})).status_code == 409
    assert (await api("POST", f"/ug/moderation/committees/{cid}/proposals", "fac2", json={"no_grace": True, "remark": "x"})).status_code == 409   # incomplete
    assert (await api("PUT", f"/ug/moderation/committees/{cid}/members", "incv", json={"seat": 2, "faculty_id": uid("fac3")})).status_code == 200
    assert uid("fac2") in {f["id"] for f in (await api("GET", "/ug/moderation/eligible-faculty", "incv")).json()}
    d = (await api("GET", f"/ug/moderation/committees/{cid}", "fac2")).json()
    assert d["my_seat"] == 1 and d["can_propose"] and d["complete"] and d["grace_limit"] == "3.00"
    assert {o["course_number"].replace(f"ZZX{H.TAG}", ""): o["grace_allowed"] for o in d["offerings"]} == {"mA": True, "mB": True, "nc": False, "ncc": False}
    assert (await api("GET", f"/ug/moderation/committees/{cid}", "fac1")).status_code == 404                    # not a member, not staff

    # validation: one credit course, one component, > 0, <= limit, <= 2 dp
    P = f"/ug/moderation/committees/{cid}/proposals"
    oA, oNC = W["off"]["mA@1"], W["off"]["nc@1"]
    assert (await api("POST", P, "fac3", json={"offering_id": oA, "component": "theory", "marks": "1"})).status_code == 403          # only Professor 1 proposes
    assert (await api("POST", P, "fac2", json={"offering_id": oNC, "component": "theory", "marks": "1"})).status_code == 400          # non-credit: no grace
    assert (await api("POST", P, "fac2", json={"offering_id": W["off"]["ncc@1"], "component": "practical", "marks": "1"})).status_code == 400
    assert (await api("POST", P, "fac2", json={"offering_id": oA, "component": "theory", "marks": "3.01"})).status_code == 422       # over the batch limit
    assert (await api("POST", P, "fac2", json={"offering_id": oA, "component": "theory", "marks": "1.005"})).status_code == 422      # 3 decimals
    assert (await api("POST", P, "fac2", json={"offering_id": oA, "component": "both", "marks": "1"})).status_code == 422
    assert (await api("POST", P, "fac2", json={"no_grace": True})).status_code == 422                                                 # zero grace needs a remark
    pv = (await api("GET", f"/ug/moderation/committees/{cid}/preview?offering_id={oA}&component=theory&marks=3", "fac2")).json()
    assert (pv["students"], pv["eligible"], pv["absent_or_excluded"], pv["capped"], pv["f_to_pass"]) == (4, 3, 1, 1, 1), pv

    # Professor 1 -> Professor 2 -> Dean
    r = await api("POST", P, "fac2", json={"offering_id": oA, "component": "theory", "marks": "3"})
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    assert (await api("POST", P, "fac2", json={"no_grace": True, "remark": "ZZTEST"})).status_code == 409                            # one in flight
    assert (await api("POST", f"/ug/moderation/proposals/{pid}/review", "fac2", json={"approve": True})).status_code == 403           # proposer cannot approve
    assert (await api("POST", f"/ug/moderation/proposals/{pid}/dean", "dean", json={"approve": True})).status_code == 409             # Dean cannot skip Professor 2
    assert (await api("POST", f"/ug/moderation/proposals/{pid}/review", "fac3", json={"approve": True})).json()["status"] == "pending_dean"
    assert (await api("POST", f"/ug/moderation/proposals/{pid}/dean", "coe", json={"approve": True})).status_code == 403
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": [W["res"]["m4"]]})
    assert "Moderation is pending" in r.json()["errors"][0]["detail"]                                                                # still blocked until the Dean approves
    assert (await api("POST", f"/ug/moderation/proposals/{pid}/dean", "dean", json={"approve": True, "remark": "ZZTEST ok"})).json()["status"] == "approved"
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": [W["res"]["m4"]]})
    assert "Recompile" in r.json()["errors"][0]["detail"], r.text

    # CoE recompiles: grace applied before the pass decision, capped, absent excluded; originals untouched; idempotent
    out = by_student(await A.compile_(("m1", "m2", "m3", "m4"), CAL[1], 1))
    assert {k: out[uid(k)]["outcome"] for k in W["res"]} == {"m1": "pass", "m2": "withheld", "m3": "withheld", "m4": "pass"}
    m1, m2, m3 = await result(W["res"]["m1"]), await result(W["res"]["m2"]), await result(W["res"]["m3"])
    assert (line(m1, "mA")["status"], line(m1, "mA")["theory_60"], line(m1, "mA")["grace_theory"]) == ("pass", "32.500", "3.00")      # 29.5 + 3: F -> pass
    assert (line(m2, "mA")["theory_60"], line(m2, "mA")["grace_theory"]) == ("60.000", "2.00")                                         # 58 + 3 -> 60, applied 2
    assert line(m3, "mA")["status"] == "F" and line(m3, "mA")["grace_theory"] is None                                                   # absent: no grace
    assert line(m1, "mA")["grace_practical"] is None and line(m1, "mB")["grace_theory"] is None                                       # one course, one component
    assert await status_of(W["sA"], "m1") == "F" and await H.scalar(
        "select o.theory_60 from ams_ug_entry_outcomes o join ams_grade_entries e on e.id = o.entry_id where e.sheet_id = :s and e.student_id = :u", s=W["sA"], u=W["u"]["m1"]) == D("29.5")
    assert m1["owed"] and {o["kind"] for o in m1["owed"]} == {"ncc_outstanding"} and m1["gpa"] is not None                              # NCC outstanding never withholds
    assert line(m1, "ncc")["status"] == "US" and line(m1, "ncc")["ncc"] and line(m1, "ncc")["grade_point"] is None and line(m1, "ncc")["credits"] is None
    assert m1["total_credits"] == 6                                                                                                    # mA 3 + mB 3: S / US excluded
    before = [{k: v for k, v in c.items()} for c in m1["courses"]]
    await A.compile_(("m1",), CAL[1], 1)
    assert (await result(W["res"]["m1"]))["courses"] == before                                                                        # recompiling never doubles the grace
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": list(W["res"].values())})
    assert len(r.json()["published"]) == 4, r.text
    assert (await api("POST", P, "fac2", json={"no_grace": True, "remark": "ZZTEST late"})).status_code == 409                     # published: frozen
    seen = {x[0] for x in (await H.sql("select distinct action from ams_audit_logs where action like 'ug.moderation.%'")).all()}
    assert {"ug.moderation.committee_create", "ug.moderation.member_appoint", "ug.moderation.propose", "ug.moderation.review_approve", "ug.moderation.dean_approve"} <= seen, seen


async def t_ncc_and_ordinary_non_credit_progression():
    p1 = await A.progress("m1")
    assert p1["progression_allowed"] and p1["ncc_outstanding"] and p1["ncc_outstanding"][0]["professional_year"] == 1
    assert (await api("PUT", f"/ug/students/{uid('m1')}/professional-year", "adm", json={"professional_year": 2})).status_code == 200    # NCC US: progresses
    r = await api("PUT", f"/ug/students/{uid('m2')}/professional-year", "adm", json={"professional_year": 2})
    assert r.status_code == 409 and "Supplementary" in r.text, r.text                                                                     # ordinary US blocks
    mine = (await api("GET", "/ug/results/mine", "m1")).json()
    assert mine and mine[0]["outcome"] == "pass"
    # the supplementary (Revised S / US sheet) clears the ordinary non-credit US; the NCC is cleared later the same way, in any later year
    await run_su("nc@1", {"m2": "S"}, gtype="revised")
    assert (await A.progress("m2"))["progression_allowed"]
    await run_su("ncc@1", {"m1": "S"}, gtype="revised")
    assert (await A.progress("m1"))["ncc_outstanding"] == []


async def t_repeat_limits_and_super_admin_override():
    await T.mk("r1", UserRole.STUDENT, W["d1"], W["pa"])
    assert (await api("PUT", f"/ug/students/{uid('r1')}/professional-year", "adm", json={"professional_year": 1})).status_code == 200
    await A.mk_course("rc", 2, 1)
    await A.mk_off("rc@1", CAL[1], "rc", 1)
    await A.run_sheet("rc@1", {"r1": FAILTH}, student_ids=["r1"])
    await A.run_sheet("rc@1", {"r1": FAILTH}, gtype="revised", student_ids=["r1"])                                                  # failed supplementary -> whole-year repeat
    await A.compile_(("r1",), CAL[1], 1)
    await A.compile_(("r1",), CAL[1], 1)                                                                         # recompiling adds no event
    rep = (await A.progress("r1"))["repeats"]
    assert rep["per_year"]["1"] == 1 and rep["total"] == 1 and rep["blocked"] == {}
    assert (await api("GET", "/ug/repeat-limits/report", "hod1")).status_code == 403
    assert uid("r1") in {s["student_id"] for s in (await api("GET", "/ug/repeat-limits/report", "adm")).json()["students"]}
    old = (settings.UG_REPEAT_LIMITS_ENFORCED, settings.UG_YEAR_REPEAT_LIMIT)
    settings.UG_REPEAT_LIMITS_ENFORCED, settings.UG_YEAR_REPEAT_LIMIT = True, 0          # configurable: 0 repeats allowed -> r1's first repeat is already over the limit
    try:
        assert "1" in (await A.progress("r1"))["repeats"]["blocked"]
        res = await A.mk_off("rc@2", CAL[2], "rc", 1)                                                            # the next batch: r1 is NOT auto-placed
        assert uid("r1") not in {str(x) for x in await A.enrolled("rc@2")}, res
        r = await api("PUT", f"/ug/students/{uid('r1')}/professional-year", "adm", json={"professional_year": 1})
        assert r.status_code == 409 and "override" in r.text, r.text
        ov = {"student_id": uid("r1"), "scope": "year", "professional_year": 1, "additional_repeats": 1}
        assert (await api("POST", "/ug/repeat-overrides", "adm", json={**ov, "reason": "short"})).status_code == 422          # reason mandatory
        assert (await api("POST", "/ug/repeat-overrides", "coe", json={**ov, "reason": "ZZTEST medical grounds accepted"})).status_code == 403
        assert (await api("POST", "/ug/repeat-overrides", "adm", json={**ov, "scope": "lifecycle", "reason": "ZZTEST medical grounds accepted"})).status_code == 422
        r = await api("POST", "/ug/repeat-overrides", "adm", json={**ov, "reason": "ZZTEST medical grounds accepted"})
        assert r.status_code == 201, r.text
        oid = r.json()["id"]
        rep = (await A.progress("r1"))["repeats"]
        assert rep["blocked"] == {} and rep["per_year"]["1"] == 1 and rep["overrides"][0]["reason"] == "ZZTEST medical grounds accepted"   # count unchanged
        assert (await api("POST", f"/ug/offerings/{W['off']['rc@2']}/sync-enrollments", "adm")).status_code == 200
        assert uid("r1") in {str(x) for x in await A.enrolled("rc@2")}                                          # placed after the override
        assert (await api("POST", f"/ug/repeat-overrides/{oid}/revoke", "adm", json={"reason": "ZZTEST entered in error"})).status_code == 200
        assert "1" in (await A.progress("r1"))["repeats"]["blocked"] and (await A.progress("r1"))["repeats"]["per_year"]["1"] == 1
        assert await T.audit_count("ug.repeat_override.create") == 1 and await T.audit_count("ug.repeat_override.revoke") == 1
    finally:
        settings.UG_REPEAT_LIMITS_ENFORCED, settings.UG_YEAR_REPEAT_LIMIT = old


async def t_internship_eligibility_us_repeat_and_unresolved():
    settings.UG_INTERNSHIP_ENABLED = True
    await T.mk("i1", UserRole.STUDENT, W["d1"], W["pa"])
    await T.mk("vcc", UserRole.VCC_DIRECTOR)
    for y in (1, 2, 3, 4):                                                                                     # one course per professional year, all passed
        assert (await api("PUT", f"/ug/students/{uid('i1')}/professional-year", "adm", json={"professional_year": y})).status_code == 200
        await A.mk_course(f"y{y}", 2, 1)
        await A.mk_off(f"y{y}@1", CAL[1], f"y{y}", y)
        await A.run_sheet(f"y{y}@1", {"i1": PASS}, student_ids=["i1"])
    await A.compile_(("i1",), CAL[1], 4)
    rid = (await H.scalar("select id from ams_ug_year_results where student_id = :u and professional_year = 4", u=W["u"]["i1"]))
    await T.moderate(CAL[1], W["pa"], 4)
    await A.compile_(("i1",), CAL[1], 4)
    assert (await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": [str(rid)]})).json()["published"] == [str(rid)]
    el = {e["student_id"]: e for e in (await api("GET", f"/ug/internship/eligible?program_id={W['pa']}", "coe")).json()}
    assert el[uid("i1")]["eligible"] and el[uid("i1")]["attempt_no"] == 1
    assert not el[uid("m3")]["eligible"] and el[uid("m3")]["reasons"]                                           # obligations outstanding
    body = {"program_id": str(W["pa"]), "calendar_id": str(CAL[2]), "title": "ZZTEST interns"}
    assert (await api("POST", "/ug/internship/batches", "coe", json={**body, "student_ids": [uid("m3")]})).status_code == 400
    assert (await api("POST", "/ug/internship/batches", "vcc", json=body)).status_code == 403
    r = await api("POST", "/ug/internship/batches", "coe", json={**body, "student_ids": [uid("i1")]})
    assert r.status_code == 201, r.text
    b1 = r.json()["id"]
    assert (await api("POST", f"/ug/internship/batches/{b1}/students", "coe", json={"student_ids": [uid("i1")]})).status_code == 400   # already in a batch: no duplicate
    assert (await api("POST", f"/ug/internship/batches/{b1}/submit", "vcc")).status_code == 409                                       # result missing
    assert (await api("PUT", f"/ug/internship/batches/{b1}/results", "vcc", json={"entries": [{"student_id": uid("i1"), "result": "X"}]})).status_code == 422
    assert (await api("PUT", f"/ug/internship/batches/{b1}/results", "coe", json={"entries": [{"student_id": uid("i1"), "result": "US"}]})).status_code == 403
    assert (await api("PUT", f"/ug/internship/batches/{b1}/results", "vcc", json={"entries": [{"student_id": uid("i1"), "result": "US"}]})).status_code == 200
    assert (await api("POST", f"/ug/internship/batches/{b1}/submit", "vcc")).json()["status"] == "submitted"
    assert (await api("POST", f"/ug/internship/batches/{b1}/publish", "coe")).status_code == 409                                      # compile first
    assert (await api("POST", f"/ug/internship/batches/{b1}/compile", "coe")).status_code == 200
    assert (await api("POST", f"/ug/internship/batches/{b1}/publish", "coe")).status_code == 200
    fin = (await api("GET", "/ug/internship/mine", "i1")).json()
    assert fin[-1]["internship_status"] == "repeat_internship" and [y["professional_year"] for y in fin[-1]["years"]] == [4]
    assert len((await api("GET", "/ug/results/mine", "i1")).json()) == 1                                                             # year results stay separate
    el = {e["student_id"]: e for e in (await api("GET", f"/ug/internship/eligible?program_id={W['pa']}", "coe")).json()}
    assert el[uid("i1")]["eligible"] and el[uid("i1")]["attempt_no"] == 2                                                             # ONE additional year
    b2 = (await api("POST", "/ug/internship/batches", "coe", json={**body, "student_ids": [uid("i1")]})).json()["id"]
    await api("PUT", f"/ug/internship/batches/{b2}/results", "vcc", json={"entries": [{"student_id": uid("i1"), "result": "US"}]})
    await api("POST", f"/ug/internship/batches/{b2}/submit", "vcc")
    await api("POST", f"/ug/internship/batches/{b2}/compile", "coe")
    assert (await api("POST", f"/ug/internship/batches/{b2}/publish", "coe")).status_code == 200
    fin = (await api("GET", "/ug/internship/mine", "i1")).json()
    assert fin[-1]["internship_status"] == "internship_unresolved" and "pending AVFU decision" in fin[-1]["label"]                     # neither complete nor failed
    el = {e["student_id"]: e for e in (await api("GET", f"/ug/internship/eligible?program_id={W['pa']}", "coe")).json()}
    assert not el[uid("i1")]["eligible"] and el[uid("i1")]["state"] == "internship_unresolved"
    assert (await api("POST", "/ug/internship/batches", "coe", json={**body, "student_ids": [uid("i1")]})).status_code == 400         # no automatic third attempt
    try:
        await H.sql("insert into ams_ug_internship_records (id, batch_id, student_id, attempt_no) values (gen_random_uuid(), :b, :u, 3)", b=b2, u=W["u"]["i1"])
        raise AssertionError("a third internship attempt must be impossible")
    except AssertionError:
        raise
    except Exception as exc:                                                                                                        # noqa: BLE001
        assert "ck_ug_internship_record_attempt" in str(exc) or "uq_ug_internship_record" in str(exc), str(exc)[:300]
    assert await H.scalar("select gpa from ams_ug_year_results where id = :r", r=rid) is not None                                     # GPA untouched by the internship


async def t_college_based_ug_students_and_hod_visibility():
    async with H.AsyncSessionLocal() as db:
        if W.get("ug_college"):           # the world's college already offers the programme: the programme has exactly this one college
            W["col"] = W["ug_college"]
        else:
            col = College(name=f"ZZTEST College {H.TAG}", code=f"ZZTC{H.TAG}"[:20])
            db.add(col)
            await db.flush()
            db.add(CollegeProgram(college_id=col.id, program_id=W["pa"]))
            await db.commit()
            W["col"] = col.id
    await T.mk("cu", UserRole.STUDENT, None, W["pa"])                                                            # a UG student with NO department
    await H.sql("update ams_users set college_id = :c where id = :u", c=W["col"], u=W["u"]["cu"])
    assert (await api("PUT", f"/ug/students/{uid('cu')}/professional-year", "adm", json={"professional_year": 1})).status_code == 200
    me = (await api("GET", "/ug/me", "cu")).json()
    assert me["is_ug"] and me["professional_year"] == 1
    offs = (await api("GET", "/courses/offerings/all", "cu")).json()
    offs = offs.get("items", offs) if isinstance(offs, dict) else offs
    assert offs and all(o.get("ug_program_id") == str(W["pa"]) for o in offs), offs[:2]
    assert (await api("GET", f"/courses/offerings/{W['off']['mA@1']}", "cu")).status_code == 200
    assert (await api("GET", f"/courses/offerings/{W['off']['mA@1']}", "spg")).status_code == 200                # PG: the unchanged department rule (same department)
    # a UG student who still carries a historical department gets exactly the same programme-based view (the department value is kept, never used)
    legacy = (await api("GET", "/courses/offerings/all", "m1")).json()
    legacy = legacy.get("items", legacy) if isinstance(legacy, dict) else legacy
    assert await H.scalar("select department_id from ams_users where id = :u", u=W["u"]["m1"]) is not None
    assert legacy and all(o.get("ug_program_id") == str(W["pa"]) for o in legacy) and {o["id"] for o in legacy} == {o["id"] for o in offs}, (len(legacy), len(offs))
    # HOD: UG students of the department's courses in a separate section; never in the department student list
    hod = (await api("GET", "/ug/department/students", "hod1")).json()
    assert {uid(k) for k in ("m1", "m2", "m3", "m4")} <= {r["student_id"] for r in hod}
    assert (await api("GET", "/ug/department/students", "hod2")).json() == []
    assert (await api("GET", "/ug/department/students", "fac1")).status_code == 403
    listed = {r["id"] for r in (await api("GET", "/students?page_size=100", "hod1")).json()["items"]}
    assert uid("spg") in listed and uid("m1") not in listed                                                    # legacy UG row with a department: not duplicated
    # Super Admin edit: a UG student may have no department but must keep a college; PG unchanged
    assert (await api("PATCH", f"/students/{uid('m1')}", "adm", json={"department_id": None})).status_code == 200, (await api("PATCH", f"/students/{uid('m1')}", "adm", json={"department_id": None})).text
    assert (await api("PATCH", f"/students/{uid('spg')}", "adm", json={"department_id": None})).status_code == 422
    assert (await api("PATCH", f"/students/{uid('cu')}", "adm", json={"college_id": None})).status_code == 422
    assert await H.scalar("select department_id from ams_users where id = :u", u=W["u"]["s1"]) is not None       # historical UG departments are never bulk-cleared
    # read-only report: UG students with no college (cu has one; m-students do not); a single College <-> Programme mapping is suggested, never written
    await H.sql("update ams_users set college_id = null where id = ANY(:ids)", ids=[W["u"][k] for k in W["u"] if k.startswith("m")])      # the m-students were given the college for the moderation tests
    before = await H.scalar("select count(*) from ams_users where college_id is null")
    rep = (await api("GET", "/ug/students/missing-college", "adm")).json()
    rows = {r["student_id"]: r for r in rep["students"]}
    assert uid("m2") in rows and uid("cu") not in rows and uid("spg") not in rows and rep["count"] == len(rep["students"])
    assert rows[uid("m2")]["suggested_college_id"] == str(W["col"]) and rows[uid("m2")]["historical_department"], rows[uid("m2")]
    assert uid("m2") not in {r["student_id"] for r in (await api("GET", "/ug/students/missing-college", "incf")).json()["students"]}   # Fishery Incharge: out of scope
    assert (await api("GET", "/ug/students/missing-college", "hod1")).status_code == 403
    assert await H.scalar("select count(*) from ams_users where college_id is null") == before                   # nothing written
    # orientation: a UG candidate needs a college, not a department; a PG candidate still needs a department
    cand = {"first_name": "ZZTEST", "last_name": "Cand", "personal_email": f"zzt{H.TAG}c@example.com", "mobile": "9876543210", "academic_year": "2026-27",
            "college_id": str(W["col"]), "program_id": str(W["pa"])}
    r = await api("POST", "/orientation/candidates", "adm", json={**cand, "avfu_email": f"zzt{H.TAG}ug@avfu.ac.in"})
    assert r.status_code == 201, r.text
    r = await api("POST", "/orientation/candidates", "adm", json={**cand, "program_id": str(W["pg"]), "avfu_email": f"zzt{H.TAG}pg@avfu.ac.in"})
    assert r.status_code == 400 and "Department" in r.text, r.text


async def t_pg_phd_is_untouched():
    # PG non-credit sheets keep the PG S / US / I path whatever UG_NONCREDIT_ENABLED says; UG S / US / NCC code is reached only through a UG offering
    from app.api.v1.endpoints import grading as g
    from app.core import ug as ugc
    sheet = type("S", (), {"scheme": "standard", "components": []})()
    assert ugc.is_su_sheet(sheet) is False and g.SU_GRADES == ("S", "US", "I")
    r = await api("POST", "/courses/offerings", "hod1", json={"calendar_id": str(CAL[1]), "course_id": str(W["course"]["ncc"]), "department_id": str(W["d1"]),
                                                              "faculty_ids": [uid("fac1")], "leader_id": uid("fac1")})
    assert r.status_code == 400                                                                                  # NCC never offered without a UG programme / year
    pg_results = await H.scalar("select count(*) from ams_ug_year_results r join ams_users u on u.id = r.student_id where u.program_id = :p", p=W["pg"])
    assert pg_results == 0


async def t_transition_of_batches_published_before_moderation():
    """Rollout: a batch partly published BEFORE moderation became mandatory. Its published students can be republished after a supplementary without moderation (audited
    as legacy); its never-published students still need the Dean-approved moderation (zero grace only - grace would change published results); nothing else is exempt."""
    CAL[9] = await H.new_calendar("ugx9", 2109)
    await mk_course("tA")
    for k in ("t1", "t2", "t3"):
        await T.mk(k, UserRole.STUDENT, W["d1"], W["pa"])
        assert (await api("PUT", f"/ug/students/{uid(k)}/professional-year", "adm", json={"professional_year": 1})).status_code == 200
    await A.mk_off("tA@9", CAL[9], "tA", 1)
    await A.run_sheet("tA@9", {"t1": PASS, "t2": F295, "t3": PASS}, student_ids=["t1", "t2", "t3"])
    out = by_student(await A.compile_(("t1", "t2", "t3"), CAL[9], 1))
    res = {k: out[uid(k)]["result_id"] for k in ("t1", "t2", "t3")}
    # simulate the pre-rollout state: t1 and t2 were published 30 days ago, when no moderation existed (the gate admits no such publication today)
    await H.sql("update ams_ug_year_results set status = 'published', published_at = now() - interval '30 days' where id = any(:r)", r=[res["t1"], res["t2"]])
    row = lambda rep: next(x for x in rep if x["calendar_id"] == str(CAL[9]))      # noqa: E731
    rep = row((await api("GET", "/ug/moderation/transition", "coe")).json())
    assert (rep["awaiting_publication"], rep["first_publication_pending"], rep["legacy_published"], rep["grace_permitted"], rep["committee_id"]) == (1, 1, 2, False, None), rep
    assert "zero grace only" in rep["action"], rep
    assert (await api("GET", "/ug/moderation/transition", "fac1")).status_code == 403
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": [res["t3"]]})
    assert "forwarded" in r.json()["errors"][0]["detail"], r.text                                                   # a FIRST publication is never exempt
    # t2's supplementary: recompiled (status back to compiled, v2) and republished without moderation - audited as legacy
    await A.run_sheet("tA@9", {"t2": PASS}, gtype="revised", student_ids=["t2"])
    out = by_student(await A.compile_(("t2",), CAL[9], 1))
    assert out[uid("t2")]["version"] == 2 and out[uid("t2")]["outcome"] == "pass"
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": [res["t2"]]})
    assert r.json()["published"] == [res["t2"]], r.text
    assert await H.scalar("select new_value->>'moderation' from ams_audit_logs where action = 'ug.result.publish' and entity_id = :r order by created_at desc limit 1",
                          r=str(res["t2"])) == "legacy_republication"
    # the committee is NOT frozen by legacy publications, but it may moderate with zero grace only
    body = {"calendar_id": str(CAL[9]), "program_id": str(W["pa"]), "professional_year": 1, "college_id": str(W["ug_college"])}
    for step, who, extra in (("forward", "coe", {}), ("decide", "incv", {"decision": "moderation"})):
        assert (await api("POST", f"/ug/batch-review/{step}", who, json={**body, **extra})).status_code == 200
    cid = (await api("POST", "/ug/moderation/committees", "incv", json=body)).json()["id"]
    for seat, fac in ((1, "fac2"), (2, "fac3")):
        assert (await api("PUT", f"/ug/moderation/committees/{cid}/members", "incv", json={"seat": seat, "faculty_id": uid(fac)})).status_code == 200
    d = (await api("GET", f"/ug/moderation/committees/{cid}", "fac2")).json()
    assert d["can_propose"] and not d["frozen"] and d["legacy_published"] == 2 and not d["grace_permitted"] and not any(o["grace_allowed"] for o in d["offerings"]), d
    P = f"/ug/moderation/committees/{cid}/proposals"
    r = await api("POST", P, "fac2", json={"offering_id": W["off"]["tA@9"], "component": "theory", "marks": "1"})
    assert r.status_code == 409 and "zero grace only" in r.text, r.text
    pid = (await api("POST", P, "fac2", json={"no_grace": True, "remark": "ZZTEST transition: zero grace"})).json()["id"]
    assert (await api("POST", f"/ug/moderation/proposals/{pid}/review", "fac3", json={"approve": True})).status_code == 200
    assert (await api("POST", f"/ug/moderation/proposals/{pid}/dean", "dean", json={"approve": True})).json()["status"] == "approved"
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": [res["t3"]]})
    assert "Recompile" in r.json()["errors"][0]["detail"], r.text
    await A.compile_(("t3",), CAL[9], 1)
    assert (await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": [res["t3"]]})).json()["published"] == [res["t3"]]
    assert (await api("GET", f"/ug/moderation/committees/{cid}", "fac2")).json()["frozen"]                       # published under moderation: frozen now
    assert (await api("POST", P, "fac2", json={"no_grace": True, "remark": "ZZTEST late"})).status_code == 409
    rep = row((await api("GET", "/ug/moderation/transition", "coe")).json())
    assert rep["awaiting_publication"] == 0 and rep["action"] == "Nothing awaiting publication.", rep
    assert await H.scalar("select count(*) from ams_ug_year_result_versions where result_id = :r and published_at is not null", r=res["t2"]) == 1   # history kept


TESTS = [
    ("world: UG students, credit / non-credit / NCC courses, year-1 offerings", t_world),
    ("UG non-credit: attendance <= 60% is P, absence AB / F, else S / US", t_su_attendance_and_absence_status),
    ("NCC: UG non-credit only, never offered to the 4th Professional", t_ncc_is_ug_only_and_years_1_to_3),
    ("moderation is mandatory; Professor 1 -> Professor 2 -> Dean; grace before pass, capped, absent excluded, idempotent", t_gradesheets_moderation_is_mandatory_and_grace_flow),
    ("NCC US progresses and stays outstanding; ordinary non-credit US blocks until a supplementary", t_ncc_and_ordinary_non_credit_progression),
    ("whole-year repeat limits: derived count, enforcement, audited Super Admin override, revoke", t_repeat_limits_and_super_admin_override),
    ("internship: eligibility, S / US, one additional year, second US unresolved, no duplicates", t_internship_eligibility_us_repeat_and_unresolved),
    ("college-based UG students; HOD UG section; PG department rules unchanged", t_college_based_ug_students_and_hod_visibility),
    ("PG/PhD untouched", t_pg_phd_is_untouched),
    ("rollout: batches published before moderation - legacy republication audited, first publications still moderated (zero grace)", t_transition_of_batches_published_before_moderation),
]

if __name__ == "__main__":
    H.entry("UG expansion", TESTS, world=False, level="UG")
