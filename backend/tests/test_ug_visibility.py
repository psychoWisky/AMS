"""UG student visibility, Programme faculty, programme level on /auth/me, PG/PhD-only workflow hardening and the Orientation session
year, over HTTP on a DISPOSABLE loopback database (tests/sap_harness.py). Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.run_on_disposable tests.test_ug_visibility"""
from tests import test_ug_workflow as T      # builds / reuses the disposable database and the UG world helpers (must come first)
from tests import sap_harness as H

from app.core.roll_number import admission_year_from_session
from app.models.academic import Semester
from app.models.user import College, CollegeProgram, Program, UserRole

W, api, uid = T.W, T.api, T.uid
X: dict = {}


def ids(rows):
    return {r["id"] for r in rows}


async def roll_search(who, key):
    r = await api("GET", "/students", who, params={"q": f"ZZ{H.TAG}{key}"[:30]})
    assert r.status_code == 200, r.text
    return {s["id"] for s in r.json()["items"]}


async def t_world():
    await T.t_a_world()
    async with H.AsyncSessionLocal() as db:
        cv = College(name=f"ZZTEST Vet College {H.TAG}", code=f"ZZTCV{H.TAG}"[:20])
        cf = College(name=f"ZZTEST Fish College {H.TAG}", code=f"ZZTCF{H.TAG}"[:20])
        cp = College(name=f"ZZTEST PG College {H.TAG}", code=f"ZZTCP{H.TAG}"[:20])
        phd = Program(name=f"ZZTEST PhD {H.TAG}", code=f"ZZTUD{H.TAG}"[:20], level="PhD", faculty="Veterinary", duration_years=3, is_active=True)
        nul = Program(name=f"ZZTEST UG NoFaculty {H.TAG}", code=f"ZZTUN{H.TAG}"[:20], level="UG", faculty=None, duration_years=4, is_active=True)
        db.add_all([cv, cf, cp, phd, nul])
        await db.flush()
        db.add_all([CollegeProgram(college_id=cv.id, program_id=W["pa"]), CollegeProgram(college_id=cf.id, program_id=W["pb"]),
                    CollegeProgram(college_id=cp.id, program_id=W["pg"]), CollegeProgram(college_id=cv.id, program_id=nul.id)])
        await db.commit()
        X.update(cv=cv.id, cf=cf.id, cp=cp.id, phd=phd.id, nul=nul.id)
    await T.mk("nodept", UserRole.STUDENT, None, W["pa"])        # a UG student with NO department (the normal UG case)
    await T.mk("nulst", UserRole.STUDENT, None, X["nul"])         # a UG student whose programme has no faculty yet
    await T.mk("sphd", UserRole.STUDENT, W["d1"], X["phd"])
    await T.mk("pgv", UserRole.INCHARGE_ACADEMIC_CELL_PG_VETERINARY)
    X["sem"] = (await H.new_semesters(W["cal"]))["odd"]
    for k, college in (("s1", X["cv"]), ("nodept", X["cv"]), ("nulst", X["cv"]), ("s5", X["cf"]), ("spg", X["cp"]), ("sphd", X["cp"])):
        await H.sql("update ams_users set college_id = :c, admission_year = 2025, academic_year_id = :a where id = :u", c=college, a=W["cal"], u=W["u"][k])


async def t_programme_faculty_create_update_validation():
    code = f"ZZTPF{H.TAG}"[:20]
    r = await api("POST", "/departments/programs", "adm", json={"name": f"ZZTEST Faculty prog {H.TAG}", "code": code, "level": "UG", "faculty": "Fishery"})
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    listed = next(p for p in (await api("GET", "/departments/programs", "adm")).json() if p["id"] == pid)
    assert listed["faculty"] == "Fishery", listed
    for bad in ("Aquaculture", "veterinary", ""):
        assert (await api("POST", "/departments/programs", "adm", json={"name": "ZZTEST bad", "code": f"ZZTPB{H.TAG}"[:20], "level": "UG", "faculty": bad})).status_code == 422, bad
        assert (await api("PUT", f"/departments/programs/{pid}", "adm", json={"faculty": bad})).status_code == 422, bad
    assert (await api("POST", "/departments/programs", "adm", json={"name": f"ZZTEST no faculty {H.TAG}", "code": f"ZZTPN{H.TAG}"[:20], "level": "PG"})).status_code == 201   # optional
    assert (await api("PUT", f"/departments/programs/{pid}", "adm", json={"faculty": "Veterinary"})).status_code == 200
    assert await H.scalar("select faculty from ams_programs where id = :p", p=pid) == "Veterinary"
    assert (await api("PUT", f"/departments/programs/{pid}", "adm", json={"name": f"ZZTEST renamed {H.TAG}"})).status_code == 200   # omitted: kept
    assert await H.scalar("select faculty from ams_programs where id = :p", p=pid) == "Veterinary"
    assert (await api("PUT", f"/departments/programs/{pid}", "adm", json={"faculty": None})).status_code == 200                       # explicit null clears
    assert await H.scalar("select faculty from ams_programs where id = :p", p=pid) is None
    assert (await api("PUT", f"/departments/programs/{pid}", "hod1", json={"faculty": "Fishery"})).status_code == 403                 # master data: Super Admin only


async def t_ug_incharge_filter_options_vet_and_fishery():
    for who, own_prog, own_col, other_progs, other_cols in (("incv", W["pa"], X["cv"], (W["pb"], W["pg"], X["phd"], X["nul"]), (X["cf"], X["cp"])),
                                                             ("incf", W["pb"], X["cf"], (W["pa"], W["pg"], X["phd"], X["nul"]), (X["cv"], X["cp"]))):
        o = (await api("GET", "/students/filter-options", who)).json()
        progs, cols = ids(o["programmes"]), ids(o["colleges"])
        assert str(own_prog) in progs and not progs & {str(p) for p in other_progs}, (who, o["programmes"])
        assert str(own_col) in cols and not cols & {str(c) for c in other_cols}, (who, o["colleges"])
        assert "2025" in o["sessions"], (who, o["sessions"])
        assert str(W["cal"]) in ids(o["academic_years"]) and str(X["sem"]) in ids(o["semesters"]) and o["departments"], who   # master data, unscoped
        assert not o["can_edit"] and not o["department_fixed"]


async def t_ug_visibility_cross_faculty_and_no_department():
    s1, s5, nd = uid("s1"), uid("s5"), uid("nodept")
    assert s1 in await roll_search("incv", "s1") and nd in await roll_search("incv", "nodept")       # Vet UG: own students, department not needed
    assert not await roll_search("incv", "s5") and not await roll_search("incf", "s1") and not await roll_search("incf", "nodept")
    assert s5 in await roll_search("incf", "s5")
    for who in ("incv", "incf"):
        assert not await roll_search(who, "spg") and not await roll_search(who, "sphd")           # never PG/PhD
    r = (await api("GET", "/students", "incv", params={"page_size": 100})).json()
    listed = {s["id"] for s in r["items"]}
    assert {s1, nd} <= listed and s5 not in listed
    assert next(s for s in r["items"] if s["id"] == nd)["department_id"] is None


async def t_null_faculty_fails_closed_until_configured():
    for who in ("incv", "incf", "pgv"):
        assert not await roll_search(who, "nulst"), who
        assert str(X["nul"]) not in ids((await api("GET", "/students/filter-options", who)).json()["programmes"]), who
    assert uid("nulst") in await roll_search("adm", "nulst")                       # global roles still see the student
    # The Super Admin sets the faculty (the UI path): the student becomes visible to that faculty's UG Incharge only.
    assert (await api("PUT", f"/departments/programs/{X['nul']}", "adm", json={"faculty": "Veterinary"})).status_code == 200
    assert uid("nulst") in await roll_search("incv", "nulst")
    assert not await roll_search("incf", "nulst") and not await roll_search("pgv", "nulst")
    assert (await api("PUT", f"/departments/programs/{X['nul']}", "adm", json={"faculty": None})).status_code == 200
    assert not await roll_search("incv", "nulst")


async def t_pg_incharge_visibility_unchanged():
    assert uid("spg") in await roll_search("pgv", "spg") and uid("sphd") in await roll_search("pgv", "sphd")
    for k in ("s1", "nodept", "s5"):
        assert not await roll_search("pgv", k), k
    o = (await api("GET", "/students/filter-options", "pgv")).json()
    progs = ids(o["programmes"])
    assert {str(W["pg"]), str(X["phd"])} <= progs and not progs & {str(W["pa"]), str(W["pb"])}
    assert str(X["cp"]) in ids(o["colleges"]) and "2025" in o["sessions"]
    assert uid("spg") in await roll_search("hod1", "spg") and not await roll_search("hod1", "s1")   # HOD: department, UG excluded (unchanged)


async def t_auth_me_program_level():
    for who, level in (("s1", "UG"), ("nodept", "UG"), ("spg", "PG"), ("sphd", "PhD"), ("hod1", None), ("incv", None), ("adm", None)):
        r = await api("GET", "/auth/me", who)
        assert r.status_code == 200 and r.json()["program_level"] == level, (who, r.json().get("program_level"))


async def t_ug_rejected_from_ppw_and_advisory_committee():
    for k in ("s1", "nodept"):     # with and without a department
        assert (await api("POST", "/ppw", k)).status_code == 403, k
        assert (await api("GET", "/ppw/me", k)).status_code == 403, k
        assert (await api("GET", "/ppw/available-courses", k)).status_code == 403, k
        r = await api("GET", "/research/committees", k)
        assert r.status_code == 200 and r.json() == [], k
    assert await H.scalar("select count(*) from ams_ppw where student_id in (:a, :b)", a=W["u"]["s1"], b=W["u"]["nodept"]) == 0
    # PG unchanged: a PG student still creates and reads their PPW.
    assert (await api("POST", "/ppw", "spg")).status_code == 201
    assert (await api("GET", "/ppw/me", "spg")).status_code == 200
    # Advisory Committee: UG students are never offered, and creation is refused server-side.
    for who in ("adm", "hod1"):
        el = {s["id"] for s in (await api("GET", "/research/committees/eligible-students", who)).json()}
        assert uid("spg") in el and uid("s1") not in el and uid("nodept") not in el, who
    r = await api("POST", "/research/committees", "adm", json={"student_id": uid("s1"), "major_advisor_id": uid("fac1"), "research_title": "ZZTEST"})
    assert r.status_code == 400 and "PG and PhD" in r.text, r.text
    r = await api("POST", "/research/committees", "hod1", json={"student_id": uid("s1"), "major_advisor_id": uid("fac1"), "research_title": "ZZTEST"})
    assert r.status_code == 400, r.text
    assert await H.scalar("select count(*) from ams_advisory_committees where student_id = :s", s=W["u"]["s1"]) == 0
    r = await api("POST", "/research/committees", "hod1", json={"student_id": uid("spg"), "major_advisor_id": uid("fac1"), "research_title": "ZZTEST PG"})
    assert r.status_code == 201, r.text                                             # PG unchanged


async def t_orientation_session_year_parsing():
    cases = {"2025-26": 2025, "2026-27": 2026, "2025-2026": 2025, "2025/26": 2025, " 2026 ": 2026, "2026": 2026, "2099-00": 2099,
             "2025-27": None, "2025-25": None, "2025-2027": None, "26": None, "1900": None, "abc": None, "Batch 2025": None, "2025-26x": None, "": None, None: None}
    for label, want in cases.items():
        assert admission_year_from_session(label) == want, (label, admission_year_from_session(label))


async def t_student_profile_filters_after_ug_associations():
    async def q(**params):
        r = await api("GET", "/students", "incv", params={"page_size": 100, **params})
        assert r.status_code == 200, r.text
        return {s["id"] for s in r.json()["items"]}
    s1, nd = uid("s1"), uid("nodept")
    assert {s1, nd} <= await q(college_id=str(X["cv"]))
    assert not await q(college_id=str(X["cf"]))
    assert {s1, nd} <= await q(program_id=str(W["pa"]))
    assert not await q(program_id=str(W["pb"]))                                      # out of scope even when asked for
    assert {s1, nd} <= await q(session=2025) and not await q(session=2024)
    assert {s1, nd} <= await q(academic_year_id=str(W["cal"]))
    assert {s1} <= await q(department_id=str(W["d1"])) and nd not in await q(department_id=str(W["d1"]))
    assert not await q(semester_id=str(X["sem"]))   # Semester needs a registration / enrollment in it (UG: allocated offerings in the UG session row); none here
    combined = await q(college_id=str(X["cv"]), program_id=str(W["pa"]), session=2025, academic_year_id=str(W["cal"]))
    assert {s1, nd} <= combined


async def t_cleanup_workflow_rows():
    """The harness teardown deletes the ZZTEST users; the PG PPW and committee created above must go first."""
    await H.sql("delete from ams_committee_members where committee_id in (select id from ams_advisory_committees where student_id = :s)", s=W["u"]["spg"])
    await H.sql("delete from ams_advisory_committees where student_id = :s", s=W["u"]["spg"])
    await H.sql("delete from ams_ppw where student_id = :s", s=W["u"]["spg"])


TESTS = [
    ("world: Vet / Fishery UG, PG, PhD, a no-faculty UG programme, colleges and a PG Incharge", t_world),
    ("Programme faculty: create / update / clear, validated, Super Admin only", t_programme_faculty_create_update_validation),
    ("UG Incharge filter options (Veterinary and Fishery): programme, college, session populated; master data unscoped", t_ug_incharge_filter_options_vet_and_fishery),
    ("UG Incharge sees own-faculty UG students, no department needed, never the other faculty or PG/PhD", t_ug_visibility_cross_faculty_and_no_department),
    ("programme with no faculty fails closed until the Super Admin sets it", t_null_faculty_fails_closed_until_configured),
    ("PG Incharge and HOD visibility unchanged", t_pg_incharge_visibility_unchanged),
    ("/auth/me program_level: UG / PG / PhD students, null for staff", t_auth_me_program_level),
    ("UG students rejected from PPW and Advisory Committee; PG unchanged", t_ug_rejected_from_ppw_and_advisory_committee),
    ("Orientation session year: 2025-26, 2026-27, numeric and invalid labels", t_orientation_session_year_parsing),
    ("Student Profile filters with correct UG associations", t_student_profile_filters_after_ug_associations),
    ("cleanup: PG PPW and committee rows", t_cleanup_workflow_rows),
]

if __name__ == "__main__":
    H.entry("UG visibility", TESTS, world=False, level="UG")
