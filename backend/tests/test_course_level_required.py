"""A course is never silently created as UG: the Programme level (UG / PG / PhD) must be stated explicitly - on the API (create and replace) and in the bulk upload (a blank cell is a
row error). Existing courses, their levels and their offerings are not touched. Disposable database. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.run_on_disposable tests.test_course_level_required"""
from tests.sap_harness import *  # noqa: F401,F403  (creates + verifies the disposable database and points the application at it - must come first)
from tests import sap_harness as H

from app.api.v1.endpoints import courses as courses_module
from app.models.user import Department, UserRole
from tests.test_academic_standing import _token

W: dict = {}


async def api(method, path, **kw):
    return await H.call(method, path, W["tok"], **kw)


async def count(number) -> int:
    return await H.scalar("select count(*) from ams_courses where course_number = :n", n=number)


async def t_world():
    async with H.AsyncSessionLocal() as db:
        d = Department(name=f"ZZTEST UG LVL {H.TAG}", code=f"ZLV{H.TAG}", stream="veterinary")
        db.add(d)
        await db.commit()
        W["dept"], W["code"] = d.id, d.code
    W["tok"] = await _token(await H.mk_user("adm", UserRole.SUPER_ADMIN))


async def t_api_create_requires_an_explicit_level_and_creates_nothing_otherwise():
    base = {"department_id": str(W["dept"]), "title": "ZZTEST level"}
    r = await api("POST", "/courses", json={**base, "course_number": f"ZZL{H.TAG}A"})
    assert r.status_code == 422 and "program_level" in r.text, r.text
    assert await count(f"ZZL{H.TAG}A") == 0, "no course was created by omission"
    assert (await api("POST", "/courses", json={**base, "course_number": f"ZZL{H.TAG}B", "program_level": ""})).status_code == 422
    assert (await api("POST", "/courses", json={**base, "course_number": f"ZZL{H.TAG}C", "program_level": "Diploma"})).status_code == 422
    for lv in ("UG", "PG", "PhD"):
        r = await api("POST", "/courses", json={**base, "course_number": f"ZZL{H.TAG}{lv}", "program_level": lv})
        assert r.status_code == 201 and r.json()["program_level"] == lv, (lv, r.text)
        W[lv] = r.json()["id"]
    # case-insensitive stated level still resolves (unchanged behaviour)
    r = await api("POST", "/courses", json={**base, "course_number": f"ZZL{H.TAG}LC", "program_level": "pg"})
    assert r.status_code == 201 and r.json()["program_level"] == "PG", r.text


async def t_replacing_a_course_also_requires_the_level_and_changes_nothing_otherwise():
    before = await H.scalar("select program_level from ams_courses where id = :i", i=W["PG"])
    r = await api("PUT", f"/courses/{W['PG']}", json={"course_number": f"ZZL{H.TAG}PG", "title": "ZZTEST level", "department_id": str(W["dept"])})
    assert r.status_code == 422, r.text
    assert await H.scalar("select program_level from ams_courses where id = :i", i=W["PG"]) == before == "PG"


async def t_bulk_upload_rejects_a_blank_programme_and_never_assumes_ug():
    rows = [{"row": 2, "values": {"Course Number": f"ZZL{H.TAG}B1", "Course Title": "ZZTEST bulk", "Department": W["code"]}},
            {"row": 3, "values": {"Course Number": f"ZZL{H.TAG}B2", "Course Title": "ZZTEST bulk", "Programme": "PG", "Department": W["code"]}},
            {"row": 4, "values": {"Course Number": f"ZZL{H.TAG}B3", "Course Title": "ZZTEST bulk", "Programme": "Diploma", "Department": W["code"]}}]
    async with H.AsyncSessionLocal() as db:
        findings, warnings, valid = await courses_module._validate_course_bulk_rows(rows, db, force_department_id=None)
    blank = [f for f in findings if f["row"] == 2]
    assert len(blank) == 1 and blank[0]["column"] == "Programme" and "required" in blank[0]["error"].lower(), findings
    assert any(f["row"] == 4 and f["column"] == "Programme" for f in findings)
    assert [(v["course_number"], v["program_level"]) for v in valid] == [(f"ZZL{H.TAG}B2".upper(), "PG")], valid      # only the explicit row is accepted


async def t_existing_courses_keep_their_levels():
    assert await H.scalar("select program_level from ams_courses where id = :i", i=W["UG"]) == "UG"
    assert await H.scalar("select program_level from ams_courses where id = :i", i=W["PhD"]) == "PhD"
    assert await H.scalar("select count(*) from ams_courses where course_number like :p and program_level is null", p=f"ZZL{H.TAG}%") == 0


TESTS = [
    ("setup", t_world),
    ("API create: an explicit level is required (nothing is created by omission); invalid refused; UG/PG/PhD accepted", t_api_create_requires_an_explicit_level_and_creates_nothing_otherwise),
    ("API replace: the level is required and the stored level is unchanged on refusal", t_replacing_a_course_also_requires_the_level_and_changes_nothing_otherwise),
    ("bulk upload: a blank Programme is a row error (never UG); only explicit rows are accepted", t_bulk_upload_rejects_a_blank_programme_and_never_assumes_ug),
    ("existing levels are untouched", t_existing_courses_keep_their_levels),
]

if __name__ == "__main__":
    entry("Course level must be explicit", TESTS, world=False, level="UG")
