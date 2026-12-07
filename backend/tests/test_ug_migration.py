"""Migrations 0076 (UG professional-year workflow) and 0080 (UG academic rules): the schema and its constraints, a clean downgrade / upgrade cycle that leaves PG/PhD data alone, and the protected
downgrade (refuses - and changes nothing - while UG data exists; drops it only with the documented override). Runs on a DISPOSABLE loopback database
(tests/sap_harness.py); the development database is never migrated. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_ug_migration"""
from tests.sap_harness import *  # noqa: F401,F403  (creates + verifies the disposable database and points the application at it - must come first)
from tests import sap_harness as H

import os
import subprocess
import sys

R75, R76, R79, R80 = "0075_sap_academic_integration", "0076_ug_workflow", "0079_research_credits", "0080_ug_academic_rules"
OVERRIDE = "AMS_ALLOW_DESTRUCTIVE_DOWNGRADE"
UG_TABLES = ("ams_ug_year_assignments", "ams_ug_entry_outcomes", "ams_ug_year_results", "ams_ug_year_result_courses", "ams_ug_year_result_versions")


def alembic(*args, **env) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "alembic", *args], capture_output=True, text=True, env={**os.environ, "SMTP_USER": "", "SMTP_PASSWORD": "", **env}, timeout=600)


async def rev() -> str:
    return await H.scalar("select version_num from alembic_version")


async def has(name) -> bool:
    return bool(await H.scalar("select to_regclass(:n) is not null", n=name))


async def has_col(table, col) -> bool:
    return await H.scalar("select count(*) from information_schema.columns where table_name = :t and column_name = :c", t=table, c=col) == 1


async def t_head_schema_and_constraints():
    assert await rev() == R80 == H.alembic_head()
    for t in UG_TABLES:
        assert await has(t), t
    assert await has_col("ams_course_offerings", "professional_year") and await has_col("ams_course_offerings", "ug_program_id") and await has_col("ams_grade_sheets", "scheme")
    for name in ("ck_offering_ug_together", "ck_offering_ug_year", "ck_grade_sheet_scheme", "ck_ug_year_assignment_year", "ck_ug_year_result_outcome", "ck_ug_year_result_status", "ck_ug_year_result_year", "ck_ug_outcome_status", "ck_ug_result_course_status"):
        assert await H.scalar("select count(*) from pg_constraint where conname = :n", n=name) == 1, name
    assert await H.scalar("select count(*) from pg_indexes where indexname = 'uq_offering_ug_course_section'") == 1
    uid = await H.mk_user("mg_ug_student")
    for bad in ("insert into ams_ug_year_assignments (id, student_id, professional_year) values (gen_random_uuid(), :s, 5)",
                "insert into ams_ug_year_assignments (id, student_id, professional_year) values (gen_random_uuid(), :s, 0)"):
        try:
            await H.sql(bad, s=uid)
            assert False, "a professional year outside 1-4 must be refused by the database"
        except AssertionError:
            raise
        except Exception:  # noqa: BLE001
            pass
    await H.sql("insert into ams_ug_year_assignments (id, student_id, professional_year) values (gen_random_uuid(), :s, 4)", s=uid)
    try:
        await H.sql("insert into ams_ug_year_assignments (id, student_id, professional_year) values (gen_random_uuid(), :s, 3)", s=uid)
        assert False, "one assignment per student"
    except AssertionError:
        raise
    except Exception:  # noqa: BLE001
        pass
    await H.sql("delete from ams_ug_year_assignments where student_id = :s", s=uid)


async def t_clean_downgrade_and_upgrade_cycle_leaves_existing_data_alone():
    sc = await H.scenario("mg_ug_clean", map_student=True, eligible=False, with_fee=False)       # PG/PhD SAP data that must survive
    sheets_before = await H.scalar("select count(*) from ams_grade_sheets")
    await H.engine.dispose()
    r = alembic("downgrade", R75)
    assert r.returncode == 0, (r.stdout + r.stderr)[-800:]
    await H.engine.dispose()
    assert await rev() == R75
    for t in UG_TABLES:
        assert not await has(t), t
    assert not await has_col("ams_course_offerings", "professional_year") and not await has_col("ams_grade_sheets", "scheme")
    assert await H.scalar("select count(*) from ams_sap_student_progression where student_id = :u", u=sc["uid"]) >= 1 and await H.scalar("select count(*) from ams_grade_sheets") == sheets_before
    r = alembic("upgrade", "head")
    assert r.returncode == 0, (r.stdout + r.stderr)[-800:]
    await H.engine.dispose()
    assert await rev() == R80
    assert await H.scalar("select count(*) from ams_grade_sheets where scheme <> 'standard'") == 0


async def t_downgrade_refuses_while_ug_data_exists_and_drops_it_only_with_the_override():
    uid = await H.mk_user("mg_ug_keep")
    await H.sql("insert into ams_ug_year_assignments (id, student_id, professional_year) values (gen_random_uuid(), :s, 2)", s=uid)
    await H.engine.dispose()
    r = alembic("downgrade", R75)
    text = r.stdout + r.stderr
    assert r.returncode != 0 and "Refusing to downgrade" in text and "professional-year assignment" in text and OVERRIDE in text, text[-600:]
    assert await rev() == R80 and await has("ams_ug_year_assignments"), "a refused downgrade changes nothing"
    assert await H.scalar("select count(*) from ams_ug_year_assignments where student_id = :s", s=uid) == 1
    r = alembic("downgrade", R75, **{OVERRIDE: "1"})
    assert r.returncode == 0, (r.stdout + r.stderr)[-800:]
    await H.engine.dispose()
    assert await rev() == R75 and not await has("ams_ug_year_assignments")
    r = alembic("upgrade", "head")
    assert r.returncode == 0, (r.stdout + r.stderr)[-800:]
    await H.engine.dispose()
    assert await rev() == R80


async def t_0080_backfills_existing_ug_rows_and_its_downgrade_is_protected():
    """Rows written under 0076-0079 (no status / percent / grade point / GPA) are backfilled from their own figures; the downgrade refuses over data that only exists after 0080."""
    from decimal import Decimal as D
    cal = await H.new_calendar("mg_ug80")
    sem = (await H.new_semesters(cal))["odd"]
    ids = {k: await H.mk_user(f"mg_ug80_{k}") for k in ("a", "b")}
    from app.models.course import Course
    async with H.AsyncSessionLocal() as db:
        c = Course(course_number=f"ZZMU{H.TAG}", title="ZZTEST 0080 course", credit_theory=2, credit_practical=1, course_type="both", program_level="UG", category="core", credit_type="credit")
        db.add(c)
        await db.commit()
        cid = c.id
    await H.engine.dispose()
    r = alembic("downgrade", R79)
    assert r.returncode == 0, (r.stdout + r.stderr)[-800:]
    await H.engine.dispose()
    assert await rev() == R79 and not await has_col("ams_ug_entry_outcomes", "status") and not await has("ams_ug_year_result_versions") and not await has_col("ams_grade_entry_marks", "carried_from_entry_id")
    import uuid
    off, sheet, res = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await H.sql("insert into ams_course_offerings (id, calendar_id, semester_id, course_id, status, max_enrollment, created_at, updated_at, professional_year, ug_program_id) "
                "values (:i, :c, :s, :k, 'published', 60, now(), now(), 1, :p)", i=off, c=cal, s=sem, k=cid, p=H.W["prog"])
    await H.sql("insert into ams_grade_sheets (id, offering_id, sheet_type, status, is_locked, gradesheet_type, scheme, practical_pass_marks, total_practical_marks, created_at, updated_at) "
                "values (:i, :o, 'final', 'approved', true, 'new', 'ug', 20, 40, now(), now())", i=sheet, o=off)
    await H.sql("insert into ams_gradesheet_components (id, sheet_id, code, name, component_type, max_marks, sort_order) values (gen_random_uuid(), :s, 'pr1', 'Practical 1', 'practical', 60, 3)", s=sheet)
    await H.sql("insert into ams_ug_year_results (id, student_id, program_id, calendar_id, professional_year, outcome, status, version) values (:i, :u, :p, :c, 1, 'pass', 'published', 1)",
                i=res, u=ids["a"], p=H.W["prog"], c=cal)
    ent = {}
    for k, total, ok in (("a", "86.666667", True), ("b", "40.000000", False)):
        ent[k] = uuid.uuid4()
        await H.sql("insert into ams_grade_entries (id, sheet_id, student_id, is_absent, updated_at) values (:e, :s, :u, false, now())", e=ent[k], s=sheet, u=ids[k])
        await H.sql("insert into ams_ug_year_assignments (id, student_id, professional_year) values (gen_random_uuid(), :u, 1)", u=ids[k])
        await H.sql("insert into ams_ug_entry_outcomes (entry_id, internal_20, practical_40, theory_papers_40, theory_60, total_100, practical_pass, theory_pass, course_pass) "
                    "values (:e, 20, 20, 20, 40, :t, :ok, :ok, :ok)", e=ent[k], t=total, ok=ok)
    await H.sql("insert into ams_ug_year_result_courses (id, result_id, offering_id, course_id, entry_id, course_number, course_title, marks, internal_20, practical_40, theory_papers_40, theory_60, "
                "total_100, practical_pass, theory_pass, course_pass) values (gen_random_uuid(), :r, :o, :k, :e, 'C', 'T', '{}'::jsonb, 20, 20, 20, 40, 86.666667, true, true, true)", r=res, o=off, k=cid, e=ent["a"])
    await H.engine.dispose()
    r = alembic("upgrade", "head")
    assert r.returncode == 0, (r.stdout + r.stderr)[-800:]
    await H.engine.dispose()
    assert await rev() == R80 and await has_col("ams_grade_entry_marks", "carried_from_entry_id")
    rows = {x[0]: tuple(x[1:]) for x in (await H.sql("select entry_id, status, percent, grade_point from ams_ug_entry_outcomes")).all()}
    assert rows[ent["a"]] == ("pass", D("86.67"), D("8.667")) and rows[ent["b"]] == ("F", D("40.00"), D("0")), rows               # a failed course never keeps a positive grade point
    line = (await H.sql("select status, percent, grade_point, credits, credit_points, attempt_kind, attempt_no, calendar_id from ams_ug_year_result_courses")).one()
    assert tuple(line) == ("pass", D("86.67"), D("8.667"), D("3.00"), D("26.0010"), "new", 1, cal), line
    assert await H.scalar("select gpa from ams_ug_year_results where id = :r", r=res) == D("8.667000") and await H.scalar("select total_credits from ams_ug_year_results where id = :r", r=res) == D("3.00")
    assert await H.scalar("select practical_pass_marks from ams_grade_sheets where id = :s", s=sheet) == D("30.00"), "the 20 / 40 rule = half of the raw maximum (60)"
    # protected downgrade: a P outcome only exists after 0080
    await H.sql("insert into ams_ug_entry_outcomes (entry_id, status) values (:e, 'P') on conflict (entry_id) do update set status = 'P'", e=ent["b"])
    await H.engine.dispose()
    r = alembic("downgrade", R79)
    text = r.stdout + r.stderr
    assert r.returncode != 0 and "Refusing to downgrade 0080_ug_academic_rules" in text and OVERRIDE in text, text[-600:]
    assert await rev() == R80 and await has_col("ams_ug_entry_outcomes", "status"), "a refused downgrade changes nothing"
    r = alembic("downgrade", R79, **{OVERRIDE: "1"})
    assert r.returncode == 0, (r.stdout + r.stderr)[-800:]
    await H.engine.dispose()
    assert await rev() == R79 and await H.scalar("select count(*) from ams_ug_entry_outcomes where entry_id = :e", e=ent["b"]) == 0 and await H.scalar("select count(*) from ams_ug_entry_outcomes where entry_id = :e", e=ent["a"]) == 1
    r = alembic("upgrade", "head")
    assert r.returncode == 0, (r.stdout + r.stderr)[-800:]
    await H.engine.dispose()
    assert await rev() == R80


TESTS = [
    ("head: UG tables, columns, constraints and index are in place; the database enforces years 1-4 and one assignment per student", t_head_schema_and_constraints),
    ("downgrade / upgrade cycle without UG data is clean and leaves PG/PhD and SAP data alone", t_clean_downgrade_and_upgrade_cycle_leaves_existing_data_alone),
    ("downgrade is refused (nothing changed) while UG data exists; the documented override drops it", t_downgrade_refuses_while_ug_data_exists_and_drops_it_only_with_the_override),
    ("0080: existing UG rows are backfilled (status, percent, grade point, credits, GPA); its downgrade is refused over P / AB data and drops it only with the override", t_0080_backfills_existing_ug_rows_and_its_downgrade_is_protected),
]

if __name__ == "__main__":
    entry("Migrations 0076 / 0080 - UG workflow and academic rules", TESTS, level="PG")
