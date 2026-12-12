"""All Student Details (BUSINESS_LOGIC.md AU), over HTTP: who may list students and which ones, role filters, personal
fields, Excel export, View Details overview.

    cd backend && .venv/bin/python -m tests.run_on_disposable tests.test_student_details
"""
import asyncio
import hashlib
import io
import sys
import uuid

import httpx
from sqlalchemy import delete, func, select, text

from app.core.config import settings
from app.core.security import create_access_token
from app.db.base import AsyncSessionLocal
from app.main import app
from app.models.research import AdvisoryCommittee, CommitteeMember
from app.models.user import Department, Program, RefreshToken, User, UserRole, UserRoleAssignment

_TAG = uuid.uuid4().hex[:6]
_DEVICE = "ZZTEST-studdet"
U: dict = {}
TOK: dict = {}
S: dict = {}
PASSED: list = []
FAILED: list = []


def record(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name if ok else (name, detail))
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


async def _call(method, url, token, **kw) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120) as c:
        return await c.request(method, f"/api/v1{url}", headers={"Authorization": f"Bearer {token}"}, **kw)


async def _mk_user(key, role, dept, *, roll=None, program=None, year=None):
    async with AsyncSessionLocal() as db:
        u = User(email=f"zztest_sd_{key}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name=f"SD{key.upper()}",
                 designation="Professor" if role != UserRole.STUDENT else None, role=role, department_id=dept.id if dept else None,
                 program_id=program.id if program else None, student_roll=roll, mobile="9876543210", gender="Female",
                 father_name="ZZ Father", is_active=True, is_verified=True, admission_year=year, must_change_password=False)
        db.add(u)
        await db.flush()
        U[key] = u.id
        if role != UserRole.STUDENT:
            db.add(UserRoleAssignment(user_id=u.id, role=role, department_id=dept.id if dept else None))
        rt = uuid.uuid4()
        db.add(RefreshToken(id=rt, user_id=u.id, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(), device_info=_DEVICE))
        await db.commit()
    TOK[key] = create_access_token(str(U[key]), {"sid": str(rt)})


async def _setup():
    settings.ENVIRONMENT = "development"
    async with AsyncSessionLocal() as db:
        if (await db.execute(text("select count(*) from ams_user_role_assignments where role in ('INCHARGE_ACADEMIC_CELL_PG_FISHERY','DPGS','REGISTRAR')"))).scalar_one():
            print("STOP: a real single-holder role (Incharge PG Fishery / DPGS / Registrar) exists; refusing to run.")
            sys.exit(2)
        d1, d2 = (await db.execute(select(Department).where(Department.code != "LPM").order_by(Department.code).limit(2))).scalars().all()
        mvsc = (await db.execute(select(Program).where(Program.code == "MVSc"))).scalar_one()      # Veterinary PG
        mfsc = (await db.execute(select(Program).where(Program.code == "MFSc"))).scalar_one()      # Fishery PG
        ugp, phdp = Program(name=f"ZZTEST UG {_TAG}", code=f"ZU{_TAG}", level="UG"), Program(name=f"ZZTEST PhD {_TAG}", code=f"ZP{_TAG}", level="PhD")
        db.add_all([ugp, phdp])    # synthetic: a fresh database may have no UG / PhD programme seeded
        await db.commit()
    S["d1"], S["d2"], S["mvsc"], S["mfsc"] = d1.id, d2.id, mvsc.id, mfsc.id
    for key, role, dept in (("hod", UserRole.HOD, d1), ("fac", UserRole.FACULTY, d1), ("ic_fish", UserRole.INCHARGE_ACADEMIC_CELL_PG_FISHERY, None),
                            ("dpgs", UserRole.DPGS, None), ("reg", UserRole.REGISTRAR, None), ("sa", UserRole.SUPER_ADMIN, None)):
        await _mk_user(key, role, dept)
    await _mk_user("vet1", UserRole.STUDENT, d1, roll=f"ZZSD-V1-{_TAG}", program=mvsc, year=2025)
    await _mk_user("vet2", UserRole.STUDENT, d2, roll=f"ZZSD-V2-{_TAG}", program=mvsc, year=2024)
    await _mk_user("fish", UserRole.STUDENT, d2, roll=f"ZZSD-F1-{_TAG}", program=mfsc, year=2025)
    await _mk_user("ug", UserRole.STUDENT, None, roll=f"ZZSD-U1-{_TAG}", program=ugp, year=2025)
    await _mk_user("phd", UserRole.STUDENT, d2, roll=f"ZZSD-P1-{_TAG}", program=phdp, year=2025)
    await _mk_user("noprog", UserRole.STUDENT, d2, roll=f"ZZSD-N1-{_TAG}", year=2025)
    async with AsyncSessionLocal() as db:
        c = AdvisoryCommittee(student_id=U["vet1"], research_title="ZZTEST", status="dpgs_approved")
        db.add(c)
        await db.flush()
        db.add(CommitteeMember(committee_id=c.id, faculty_id=U["fac"], role="major_advisor", accepted=True))
        await db.commit()


async def _teardown():
    async with AsyncSessionLocal() as db:
        uids = select(User.id).where(User.email.like(f"%{_TAG}@%"))
        cids = select(AdvisoryCommittee.id).where(AdvisoryCommittee.student_id.in_(uids))
        await db.execute(delete(CommitteeMember).where(CommitteeMember.committee_id.in_(cids)))
        await db.execute(delete(AdvisoryCommittee).where(AdvisoryCommittee.student_id.in_(uids)))
        await db.execute(delete(RefreshToken).where(RefreshToken.device_info == _DEVICE))
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(uids)))
        await db.execute(delete(User).where(User.email.like(f"%{_TAG}@%")))
        await db.execute(delete(Program).where(Program.code.in_([f"ZU{_TAG}", f"ZP{_TAG}"])))
        await db.commit()


async def _mine(who, **params) -> set:
    r = await _call("GET", "/students", TOK[who], params={"q": f"ZZSD-", "page_size": 100, **params})
    assert r.status_code == 200, (who, r.status_code, r.text)
    return {x["student_roll"].split("-")[1] for x in r.json()["items"] if _TAG in (x["student_roll"] or "")}


async def t_scope():
    for who in ("sa", "dpgs", "reg"):
        assert await _mine(who) == {"V1", "V2", "F1", "U1", "P1", "N1"}, who
    assert await _mine("hod") == {"V1"}, "HOD: own department only"
    assert await _mine("ic_fish") == {"F1"}, "Incharge PG Fishery: Fishery PG programmes only"
    assert await _mine("fac") == {"V1"}, "Faculty: only students on whose Advisory Committee they sit"
    assert (await _call("GET", "/students", TOK["vet1"])).status_code == 403, "a student has no student list"
    assert (await _call("GET", f"/students/{U['fish']}", TOK["hod"])).status_code == 404, "outside scope is 404"
    assert (await _call("GET", f"/students/{U['fish']}/overview", TOK["hod"])).status_code == 404
    assert (await _call("PATCH", f"/students/{U['vet1']}", TOK["dpgs"], json={"mobile": "9000000000"})).status_code == 403, "read-only"


async def t_filters():
    assert await _mine("sa", session=2024) == {"V2"}
    assert await _mine("sa", program_id=str(S["mfsc"])) == {"F1"}
    assert await _mine("hod", department_id=str(S["d2"])) == set(), "an HOD cannot widen to another department"
    o = (await _call("GET", "/students/filter-options", TOK["hod"])).json()
    assert o["department_fixed"] and [d["id"] for d in o["departments"]] == [str(S["d1"])] and not o["can_edit"], o
    assert "2025" in o["sessions"] and "2024" not in o["sessions"], "sessions within the HOD's scope"
    o = (await _call("GET", "/students/filter-options", TOK["ic_fish"])).json()
    ids = {p["id"] for p in o["programmes"]}
    assert str(S["mfsc"]) in ids and str(S["mvsc"]) not in ids, "Incharge sees only in-scope programmes"
    assert (await _call("GET", "/students/filter-options", TOK["sa"])).json()["can_edit"] is True


async def t_personal_fields():
    def row(who):
        return next(x for x in who["items"] if x["student_roll"] == f"ZZSD-V1-{_TAG}")
    reg = row((await _call("GET", "/students", TOK["reg"], params={"q": f"ZZSD-V1-{_TAG}"})).json())
    hod = row((await _call("GET", "/students", TOK["hod"], params={"q": f"ZZSD-V1-{_TAG}"})).json())
    assert reg["mobile"] is None and reg["father_name"] is None and "must_change_password" not in reg, reg
    assert hod["mobile"] == "9876543210" and hod["father_name"] == "ZZ Father", hod
    assert "abc_id" not in reg and "abc_id" not in hod


async def t_export_and_overview():
    from openpyxl import load_workbook
    r = await _call("GET", "/students/export", TOK["hod"], params={"q": "ZZSD-"})
    assert r.status_code == 200 and "spreadsheetml" in r.headers["content-type"], r.text
    rows = list(load_workbook(io.BytesIO(r.content)).active.values)
    assert rows[0][:6] == ("SL No", "College", "Department", "Programme", "Roll No", "Name") and "Mobile" in rows[0]
    assert [x[4] for x in rows[1:] if _TAG in (x[4] or "")] == [f"ZZSD-V1-{_TAG}"], "export follows the HOD scope"
    rows = list(load_workbook(io.BytesIO((await _call("GET", "/students/export", TOK["reg"], params={"q": "ZZSD-"})).content)).active.values)
    assert "Mobile" not in rows[0], "no personal columns for the Registrar"
    o = (await _call("GET", f"/students/{U['vet1']}/overview", TOK["dpgs"])).json()
    assert o["committee"]["members"][0]["role"] == "Major Advisor" and o["committee"]["members"][0]["name"], o["committee"]
    assert [w["module"] for w in o["workflows"]] == ["PPW", "Synopsis", "Thesis", "Progress Report"]
    assert o["session"] == "2025"


async def t_program_level():
    """Student rows and the overview carry Program.level (UG / PG / PhD; null without a programme) so the UI can hide PG/PhD-only
    sections for UG. The overview still returns every workflow tile (Progress Report included); hiding is a UI decision."""
    rows = {x["student_roll"].split("-")[1]: x for x in (await _call("GET", "/students", TOK["sa"], params={"q": "ZZSD-", "page_size": 100})).json()["items"]
            if _TAG in (x["student_roll"] or "")}
    assert {k: rows[k]["program_level"] for k in ("U1", "V1", "P1", "N1")} == {"U1": "UG", "V1": "PG", "P1": "PhD", "N1": None}, rows
    for key, level in (("ug", "UG"), ("vet1", "PG"), ("phd", "PhD"), ("noprog", None)):
        o = (await _call("GET", f"/students/{U[key]}/overview", TOK["sa"])).json()
        assert o["program_level"] == level, (key, o["program_level"])
        assert [w["module"] for w in o["workflows"]] == ["PPW", "Synopsis", "Thesis", "Progress Report"], key
    assert "U1" not in await _mine("hod"), "an HOD's list still excludes UG rows"


async def main():
    await _setup()
    try:
        for name, fn in {
            "SCOPE: SA/DPGS/Registrar all; HOD own department; Incharge programme scope; faculty/student 403; read-only": t_scope,
            "FILTERS: session, programme; HOD department fixed; role-scoped filter options": t_filters,
            "PERSONAL FIELDS: hidden from Registrar, shown to HOD; no ABC ID; flag only for SA": t_personal_fields,
            "PROGRAM LEVEL: list rows and overview carry UG/PG/PhD, null without a programme": t_program_level,
            "EXPORT + OVERVIEW: scoped .xlsx with role columns; committee and workflow statuses": t_export_and_overview,
        }.items():
            try:
                await fn()
                record(name, True)
            except Exception as e:  # noqa: BLE001
                record(name, False, f"{type(e).__name__}: {e}")
    finally:
        await _teardown()
        async with AsyncSessionLocal() as db:
            left = (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"%{_TAG}@%")))).scalar_one()
        record("cleanup", left == 0, str(left))
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
