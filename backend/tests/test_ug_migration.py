"""Migration 0076 (UG professional-year workflow): the schema and its constraints, a clean downgrade / upgrade cycle that leaves PG/PhD data alone, and the protected
downgrade (refuses - and changes nothing - while UG data exists; drops it only with the documented override). Runs on a DISPOSABLE loopback database
(tests/sap_harness.py); the development database is never migrated. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_ug_migration"""
from tests.sap_harness import *  # noqa: F401,F403  (creates + verifies the disposable database and points the application at it - must come first)
from tests import sap_harness as H

import os
import subprocess
import sys

R75, R76 = "0075_sap_academic_integration", "0076_ug_workflow"
OVERRIDE = "AMS_ALLOW_DESTRUCTIVE_DOWNGRADE"
UG_TABLES = ("ams_ug_year_assignments", "ams_ug_entry_outcomes", "ams_ug_year_results", "ams_ug_year_result_courses")


def alembic(*args, **env) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "alembic", *args], capture_output=True, text=True, env={**os.environ, "SMTP_USER": "", "SMTP_PASSWORD": "", **env}, timeout=600)


async def rev() -> str:
    return await H.scalar("select version_num from alembic_version")


async def has(name) -> bool:
    return bool(await H.scalar("select to_regclass(:n) is not null", n=name))


async def has_col(table, col) -> bool:
    return await H.scalar("select count(*) from information_schema.columns where table_name = :t and column_name = :c", t=table, c=col) == 1


async def t_head_schema_and_constraints():
    assert await rev() == R76 == H.alembic_head()
    for t in UG_TABLES:
        assert await has(t), t
    assert await has_col("ams_course_offerings", "professional_year") and await has_col("ams_course_offerings", "ug_program_id") and await has_col("ams_grade_sheets", "scheme")
    for name in ("ck_offering_ug_together", "ck_offering_ug_year", "ck_grade_sheet_scheme", "ck_ug_year_assignment_year", "ck_ug_year_result_outcome", "ck_ug_year_result_status", "ck_ug_year_result_year"):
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
    assert await rev() == R76
    assert await H.scalar("select count(*) from ams_grade_sheets where scheme <> 'standard'") == 0


async def t_downgrade_refuses_while_ug_data_exists_and_drops_it_only_with_the_override():
    uid = await H.mk_user("mg_ug_keep")
    await H.sql("insert into ams_ug_year_assignments (id, student_id, professional_year) values (gen_random_uuid(), :s, 2)", s=uid)
    await H.engine.dispose()
    r = alembic("downgrade", R75)
    text = r.stdout + r.stderr
    assert r.returncode != 0 and "Refusing to downgrade" in text and "professional-year assignment" in text and OVERRIDE in text, text[-600:]
    assert await rev() == R76 and await has("ams_ug_year_assignments"), "a refused downgrade changes nothing"
    assert await H.scalar("select count(*) from ams_ug_year_assignments where student_id = :s", s=uid) == 1
    r = alembic("downgrade", R75, **{OVERRIDE: "1"})
    assert r.returncode == 0, (r.stdout + r.stderr)[-800:]
    await H.engine.dispose()
    assert await rev() == R75 and not await has("ams_ug_year_assignments")
    r = alembic("upgrade", "head")
    assert r.returncode == 0, (r.stdout + r.stderr)[-800:]
    await H.engine.dispose()
    assert await rev() == R76


TESTS = [
    ("head: UG tables, columns, constraints and index are in place; the database enforces years 1-4 and one assignment per student", t_head_schema_and_constraints),
    ("downgrade / upgrade cycle without UG data is clean and leaves PG/PhD and SAP data alone", t_clean_downgrade_and_upgrade_cycle_leaves_existing_data_alone),
    ("downgrade is refused (nothing changed) while UG data exists; the documented override drops it", t_downgrade_refuses_while_ug_data_exists_and_drops_it_only_with_the_override),
]

if __name__ == "__main__":
    entry("Migration 0076 - UG professional-year workflow", TESTS, level="PG")
