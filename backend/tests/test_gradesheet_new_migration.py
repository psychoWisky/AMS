"""Migration 0072 (several NEW gradesheets per course offering): the one-per-offering unique index is dropped, a second New gradesheet is accepted by the database,
the downgrade refuses (and changes nothing) while any offering has more than one New gradesheet, and recreates the old index once that is no longer the case.

Runs on a DISPOSABLE loopback database (tests/sap_harness.py); the development database is never migrated. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_gradesheet_new_migration"""
from tests.sap_harness import *  # noqa: F401,F403  (creates + verifies the disposable database and points the application at it - must come first)
from tests import sap_harness as H
import os
import subprocess
import sys
import uuid
from datetime import date

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models.academic import AcademicCalendar, Semester
from app.models.course import Course, CourseOffering
from app.models.grading import GradeSheet
from app.models.user import Department, User, UserRole

HEAD, PREV = H.alembic_head(), "0071_seed_sap_admin_user"
INDEX = "uq_gradesheet_new_per_offering"
MADE: dict = {}


def alembic(*args) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "alembic", *args], capture_output=True, text=True, env={**os.environ, "SMTP_USER": "", "SMTP_PASSWORD": ""}, timeout=600)


async def rev() -> str:
    return await H.scalar("select version_num from alembic_version")


async def index_def():
    return await H.scalar("select indexdef from pg_indexes where indexname = :i", i=INDEX)


async def n_sheets(offering) -> int:
    return await H.scalar("select count(*) from ams_grade_sheets where offering_id = :o and gradesheet_type = 'new'", o=offering)


async def _make_offerings():
    async with H.AsyncSessionLocal() as db:
        dept = (await db.execute(select(Department).limit(1))).scalar_one()
        cal = AcademicCalendar(name=f"ZZTEST SP2 {H.TAG} mig72", academic_year="2099-72", start_date=date(2099, 1, 1), end_date=date(2099, 12, 31), status="active")
        db.add(cal)
        await db.flush()
        sem = Semester(calendar_id=cal.id, name="Semester I", sem_type="odd", start_date=date(2099, 1, 1), end_date=date(2099, 6, 30))
        creator = User(email=H.email("gs72"), first_name="ZZTEST", last_name="GS72", role=UserRole.FACULTY, is_active=True, is_verified=True)
        db.add_all([sem, creator])
        await db.flush()
        offs = []
        for i in (1, 2):
            c = Course(course_number=f"ZZ72-{i}-{H.TAG}", title=f"ZZTEST mig72 {i}", department_id=dept.id, credit_theory=2, credit_practical=0, course_type="theory", program_level="PG",
                       category="core", credit_type="credit", created_by=creator.id)
            db.add(c)
            await db.flush()
            o = CourseOffering(calendar_id=cal.id, semester_id=sem.id, course_id=c.id, department_id=dept.id, status="published", created_by=creator.id)
            db.add(o)
            await db.flush()
            offs.append(o.id)
        await db.commit()
        MADE.update(cal=cal.id, sem=sem.id, creator=creator.id, offerings=offs)


async def _sheet(offering, gtype="new"):
    # raw insert: this test also runs at the older 0071 schema, which has no `scheme` column (added by 0076) that the ORM model would write
    sid = uuid.uuid4()
    await H.sql("insert into ams_grade_sheets (id, offering_id, sheet_type, gradesheet_type, status, created_by, is_locked, created_at, updated_at) values (:i, :o, 'final', :t, 'draft', :c, false, now(), now())",
                i=sid, o=offering, t=gtype, c=MADE["creator"])
    return sid


async def _cleanup():
    await H.sql("delete from ams_grade_sheets where offering_id = any(:o)", o=MADE.get("offerings", []))
    await H.sql("delete from ams_course_offerings where id = any(:o)", o=MADE.get("offerings", []))
    await H.sql("delete from ams_courses where course_number like :p", p=f"ZZ72-%-{H.TAG}")
    await H.sql("delete from ams_semesters where calendar_id = :c", c=MADE.get("cal", uuid.uuid4()))
    await H.sql("delete from ams_academic_calendars where id = :c", c=MADE.get("cal", uuid.uuid4()))
    await H.sql("delete from ams_users where id = :u", u=MADE.get("creator", uuid.uuid4()))


async def t_at_the_head_the_one_per_offering_index_is_gone_and_a_second_new_sheet_is_accepted():
    assert await rev() == HEAD and HEAD[:4] >= "0072", (await rev(), HEAD)
    assert await index_def() is None, "the unique partial index no longer exists at the head"
    await _make_offerings()
    o1, o2 = MADE["offerings"]
    await _sheet(o1)
    await _sheet(o1)                                                    # a second New sheet for the SAME offering: accepted by the database
    await _sheet(o2)
    assert await n_sheets(o1) == 2 and await n_sheets(o2) == 1


async def t_downgrade_refuses_while_an_offering_has_several_new_sheets_and_changes_nothing():
    o1, o2 = MADE["offerings"]
    r = alembic("downgrade", PREV)
    text = r.stdout + r.stderr
    assert r.returncode != 0 and "Refusing to downgrade" in text and "more than one New gradesheet" in text, text[-500:]
    assert await rev() == HEAD, "the refused downgrade stayed at the head"
    assert await index_def() is None, "no index was (re)created"
    assert await n_sheets(o1) == 2 and await n_sheets(o2) == 1, "no sheet was changed or removed"


async def t_downgrade_recreates_the_old_unique_index_once_each_offering_has_at_most_one_new_sheet():
    o1, o2 = MADE["offerings"]
    await H.sql("delete from ams_grade_sheets where id = (select id from ams_grade_sheets where offering_id = :o and gradesheet_type = 'new' order by created_at desc, id desc limit 1)", o=o1)
    assert await n_sheets(o1) == 1
    await H.engine.dispose()
    r = alembic("downgrade", PREV)
    assert r.returncode == 0 and await rev() == PREV, (r.stdout + r.stderr)[-500:]
    d = await index_def()
    assert d is not None and "UNIQUE" in d and "(offering_id)" in d and "gradesheet_type" in d and "new" in d, d
    try:                                                                 # the old rule is back: a second New sheet is refused by the database
        await _sheet(o1)
        raise AssertionError("the recreated index accepted a second New gradesheet")
    except IntegrityError:
        pass
    await _sheet(o1, "repeat")                                          # the other types were never restricted
    await H.engine.dispose()
    r = alembic("upgrade", "head")
    assert r.returncode == 0 and await rev() == HEAD and await index_def() is None, (r.stdout + r.stderr)[-500:]
    assert await n_sheets(o1) == 1 and await n_sheets(o2) == 1, "no data was touched by either direction"


async def t_model_declares_no_such_index():
    from app.models.grading import GradeSheet as G
    assert INDEX not in {i.name for i in G.__table__.indexes}, "the model matches the migrated schema"


TESTS = [
    ("head: the one-New-per-offering index is gone; the database accepts a second New gradesheet for one offering", t_at_the_head_the_one_per_offering_index_is_gone_and_a_second_new_sheet_is_accepted),
    ("downgrade refuses (and changes nothing) while an offering has several New gradesheets", t_downgrade_refuses_while_an_offering_has_several_new_sheets_and_changes_nothing),
    ("downgrade recreates the old unique index once every offering has at most one New sheet; re-upgrade drops it again", t_downgrade_recreates_the_old_unique_index_once_each_offering_has_at_most_one_new_sheet),
    ("the model no longer declares the index (schema parity)", t_model_declares_no_such_index),
]


async def _cleanup_test():
    await _cleanup()


TESTS.append(("(cleanup of the rows this module created)", _cleanup_test))

if __name__ == "__main__":
    entry("Migration 0072 - several New gradesheets per course offering", TESTS, world=False)
