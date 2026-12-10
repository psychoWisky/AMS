"""Migrations 0074 (published result versions) and 0075 (SAP academic integration): the schema, the backfill, the replaced database guards and the protected downgrades
(refuse - and change nothing - when history would be lost or contradicted; drop everything only with the documented override).

Runs on a DISPOSABLE loopback database (tests/sap_harness.py); the development database is never migrated. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_integration_migrations"""
from tests.sap_harness import *  # noqa: F401,F403  (creates + verifies the disposable database and points the application at it - must come first)
from tests import sap_harness as H

import os
import subprocess
import sys
import uuid
from sqlalchemy import event, text as sqltext
from sqlalchemy.orm import Session
from datetime import date, datetime, timezone

from app.core.withdrawal import _freeze_withdrawn
from app.models.academic import Semester
from app.models.course import Course, CourseOffering
from app.models.grading import StudentSemesterResult, StudentSemesterResultCourse
from app.models.user import UserRole
from decimal import Decimal
from tests.test_sap_academic_integration import Enforced, set_elig

R73, R74, R75 = "0073_login_otps", "0074_result_versions", "0075_sap_academic_integration"
OVERRIDE = "SAP_ALLOW_DESTRUCTIVE_DOWNGRADE"

# This file runs today's code on pre-0078 schemas, where the withdrawal freeze has no column to read.
event.remove(Session, "before_flush", _freeze_withdrawn)


def alembic(*args, **env) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "alembic", *args], capture_output=True, text=True, env={**os.environ, "SMTP_USER": "", "SMTP_PASSWORD": "", **env}, timeout=600)


async def rev() -> str:
    return await H.scalar("select version_num from alembic_version")


async def has_table(name) -> bool:
    return bool(await H.scalar("select to_regclass(:n) is not null", n=name))


async def guard() -> str:
    return await H.scalar("select pg_get_functiondef('sap_admission_guard'::regproc)")


async def n_sap_tables() -> int:
    return await H.scalar("select count(*) from pg_tables where tablename like 'ams_sap_%'")


async def t_head_has_the_new_schema_and_guards():
    assert await rev() == H.alembic_head() and H.alembic_head() >= R75              # 0076 (UG workflow) follows 0075 and is covered by tests/test_ug_migration.py
    for t in ("ams_student_semester_result_versions", "ams_sap_standing_checks", "ams_sap_repeat_placements"):
        assert await has_table(t), t
    assert await n_sap_tables() == 38
    for tbl, col in (("ams_sap_admission_windows", "ams_semester_id"), ("ams_sap_student_progression", "ams_semester_id")):
        assert await H.scalar("select count(*) from information_schema.columns where table_name = :t and column_name = :c", t=tbl, c=col) == 1
    g = await guard()
    assert "ams_sap_repeat_placements" in g and "IN ('rejected', 'cancelled')" in g and "OLD.status = 'completed'" in g
    assert "repeat_admission" in await H.scalar("select pg_get_constraintdef(oid) from pg_constraint where conname = 'ck_sap_progression_cause'")
    assert "cancelled" in await H.scalar("select pg_get_constraintdef(oid) from pg_constraint where conname = 'ck_sap_reopening_status'")
    assert "ams_semester_id" in await H.scalar("select pg_get_functiondef('sap_progression_guard'::regproc)")
    assert await H.scalar("select count(*) from pg_indexes where indexname = 'uq_sap_repeat_one_active'") == 1
    assert await H.scalar("select count(*) from pg_trigger where tgname = 'trg_ams_sap_standing_checks_append_only'") == 1


async def t_0075_downgrade_refuses_while_data_would_be_lost_and_drops_cleanly_with_the_override():
    sc = await H.scenario("mg_soft", map_student=True, eligible=False, with_fee=False)         # a mapped window and a mapped progression row exist now
    await H.mk_user("mg_student", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])      # while at head: today's User model needs the newest columns
    await H.engine.dispose()
    before = (await rev(), await n_sap_tables(), await guard())
    r = alembic("downgrade", R74)
    text = r.stdout + r.stderr
    assert r.returncode != 0 and "Refusing to downgrade" in text and "mapped" in text and OVERRIDE in text, text[-600:]
    assert (await rev(), await n_sap_tables(), await guard()) == before, "a refused downgrade changes nothing"
    r = alembic("downgrade", R74, **{OVERRIDE: "1"})
    assert r.returncode == 0, (r.stdout + r.stderr)[-800:]
    await H.engine.dispose()
    assert await rev() == R74 and await n_sap_tables() == 36
    for t in ("ams_sap_standing_checks", "ams_sap_repeat_placements"):
        assert not await has_table(t), t
    assert await H.scalar("select count(*) from information_schema.columns where table_name = 'ams_sap_student_progression' and column_name = 'ams_semester_id'") == 0
    g = await guard()
    assert "ams_sap_repeat_placements" not in g and "OLD.status IN ('completed', 'cancelled')" in g, "the previous guard is restored exactly"
    assert "repeat_admission" not in await H.scalar("select pg_get_constraintdef(oid) from pg_constraint where conname = 'ck_sap_progression_cause'")
    assert await H.scalar("select count(*) from ams_sap_semester_admissions") == 0 and await H.scalar("select count(*) from ams_sap_student_progression where student_id = :u", u=sc["uid"]) >= 1, "SAP data survives"


async def t_0074_backfills_published_results_and_its_downgrade_protects_published_versions():
    # now at 0074: protect the versions that exist nowhere else
    await H.engine.dispose()
    cal = await H.new_calendar("mg_calendar")
    sem = (await H.new_semesters(cal))["odd"]
    s = H.U["mg_student"]
    now = datetime.now(timezone.utc)
    async with H.AsyncSessionLocal() as db:
        c = type("C", (), {"id": uuid.uuid4()})()      # raw insert: the ORM model already carries `is_ncc` (0086), which this older schema does not have
        await db.execute(sqltext("insert into ams_courses (id, course_number, title, credit_theory, credit_practical, course_type, program_level, category, credit_type, status, created_at, updated_at) "
                                 "values (:i, :n, 'ZZTEST migration course', 2, 0, 'theory', 'PG', 'core', 'credit', 'active', now(), now())"), {"i": c.id, "n": f"ZZMG{H.TAG}"})
        o = type("O", (), {"id": uuid.uuid4()})()      # raw insert: the ORM model already carries the 0076 UG columns, which this older schema does not have
        await db.execute(sqltext("insert into ams_course_offerings (id, calendar_id, semester_id, course_id, status, max_enrollment, created_at, updated_at) values (:i, :c, :s, :k, 'published', 60, now(), now())"), {"i": o.id, "c": cal, "s": sem, "k": c.id})
        r = StudentSemesterResult(student_id=s, semester_id=sem, calendar_id=cal, result_status="pass", status="published", version=3, gpa=Decimal("6.5"), student_name="ZZTEST", compiled_at=now, published_at=now)
        db.add(r)
        await db.flush()
        db.add(StudentSemesterResultCourse(result_id=r.id, offering_id=o.id, course_id=c.id, course_number="C1", course_title="One", credits=Decimal("2"), grade_letter="F", grade_points=Decimal("0"),
                                           credit_points=Decimal("0"), sort_order=0))
        await db.commit()
        rid = r.id
    await H.sql("insert into ams_student_semester_result_versions (id, result_id, student_id, semester_id, version, result_status, withheld, f_count, lines, published_at, source) "
                "values (gen_random_uuid(), :r, :s, :m, 9, 'pass', false, 0, '[]'::jsonb, now(), 'publish')", r=rid, s=s, m=sem)
    before = (await rev(), await has_table("ams_student_semester_result_versions"))
    res = alembic("downgrade", R73)
    text = res.stdout + res.stderr
    assert res.returncode != 0 and "Refusing to downgrade" in text and "AMS_ALLOW_DESTRUCTIVE_DOWNGRADE" in text, text[-500:]
    assert (await rev(), await has_table("ams_student_semester_result_versions")) == before, "nothing changed"
    await H.sql("delete from ams_student_semester_result_versions where source = 'publish'")           # backfilled rows alone can always be dropped
    assert alembic("downgrade", R73).returncode == 0
    await H.engine.dispose()
    assert await rev() == R73 and not await has_table("ams_student_semester_result_versions")
    res = alembic("upgrade", R74)
    assert res.returncode == 0, (res.stdout + res.stderr)[-600:]
    await H.engine.dispose()
    row = (await H.sql("select source, version, f_count, withheld, jsonb_array_length(lines), lines -> 0 ->> 'grade_letter', lines -> 0 ->> 'course_number' from ams_student_semester_result_versions where result_id = :r", r=rid)).all()
    assert [tuple(x) for x in row] == [("baseline", 3, 1, True, 1, "F", "C1")], row
    assert alembic("upgrade", "head").returncode == 0
    await H.engine.dispose()
    assert await rev() == H.alembic_head()


async def t_0075_refuses_to_downgrade_over_history_it_cannot_represent_even_with_the_override():
    sc = await H.scenario("mg_hard", with_fee=False)                                                  # a CANCELLED admission that is then REOPENED: the old schema can not hold that
    await H.apply(sc)
    assert (await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/cancel", sc["admin"], json={"remark": "ZZTEST"})).status_code == 200
    assert (await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/reopen", sc["admin"], json={"remark": "ZZTEST resolved"})).status_code == 200
    await H.engine.dispose()
    before = (await rev(), await n_sap_tables(), await guard())
    r = alembic("downgrade", R74, **{OVERRIDE: "1"})
    text = r.stdout + r.stderr
    assert r.returncode != 0 and "reopening(s) of a cancelled admission" in text and "no override" in text.lower(), text[-600:]
    assert (await rev(), await n_sap_tables(), await guard()) == before, "nothing changed"


TESTS = [
    ("head: new tables, columns, indexes, trigger, replaced guards and relaxed checks are in place (38 SAP tables)", t_head_has_the_new_schema_and_guards),
    ("0075 downgrade: refused (nothing changed) while mapped data exists; with the override it drops cleanly and restores the previous guards and checks", t_0075_downgrade_refuses_while_data_would_be_lost_and_drops_cleanly_with_the_override),
    ("0074: published versions protect the downgrade; a baseline snapshot of the current published state is written on upgrade (no history is invented)", t_0074_backfills_published_results_and_its_downgrade_protects_published_versions),
    ("0075 downgrade is refused over a reopened cancelled admission even with the override", t_0075_refuses_to_downgrade_over_history_it_cannot_represent_even_with_the_override),
]

if __name__ == "__main__":
    entry("Migrations 0074 / 0075 - AMS-SAP academic integration", TESTS, level="PG")
