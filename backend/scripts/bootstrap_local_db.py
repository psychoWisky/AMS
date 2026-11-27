"""Bootstrap a LOCAL development database from scratch (never run against a shared/production database).

The Alembic history cannot build an empty database: `0001_baseline` is a no-op that assumes the tables `seed.py` once
created already exist. This script reproduces that bootstrap for a fresh local `ams_db`:

  1. `seed.py` (demo users, departments, programmes, courses);
  2. `create_all` over EVERY model (seed.py imports only some of them);
  3. the master data the HTTP test suites look up by code (department LPM, programmes MVSc / PhD(F) / MFSc / Ph.D(V))
     one `ams_roles` system row per role, and the three standard designations;
  4. the single-holder role index, which exists only in migrations;
  5. `alembic stamp head`.

shortcut: other migration-only indexes/constraints are NOT recreated, so the schema is close to but not identical with
a migrated database; restore a schema dump from the team when an exact copy is needed.

    cd backend && .venv/bin/python -m scripts.bootstrap_local_db
"""
import asyncio
import importlib
import pkgutil
import subprocess
import sys

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models as models_pkg
import seed
from app.core.config import settings
from app.db.base import Base
from app.models.user import Department, Designation, Program, Role, UserRole

SINGLE_HOLDER_ROLES = (
    "'INCHARGE_ACADEMIC_CELL_PG_VETERINARY', 'INCHARGE_ACADEMIC_CELL_UG_VETERINARY', "
    "'INCHARGE_ACADEMIC_CELL_PG_FISHERY', 'INCHARGE_ACADEMIC_CELL_UG_FISHERY', "
    "'DPGS', 'VICE_CHANCELLOR', 'REGISTRAR', 'CONTROLLER_OF_EXAMINATION', 'SAP_FINANCE'"
)  # as left by migration 0061_sap_finance_role
PROGRAMMES = [("Master of Veterinary Science", "MVSc", "PG", "Veterinary"), ("Doctor of Philosophy (Veterinary)", "Ph.D(V)", "PhD", "Veterinary"),
              ("Master of Fishery Science", "MFSc", "PG", "Fishery"), ("Doctor of Philosophy (Fishery)", "PhD(F)", "PhD", "Fishery")]


async def main() -> None:
    if settings.ENVIRONMENT != "development" or "localhost" not in settings.DATABASE_URL:
        sys.exit("refusing: only for ENVIRONMENT=development on a localhost database")
    for m in pkgutil.iter_modules(models_pkg.__path__):
        importlib.import_module(f"app.models.{m.name}")
    engine = create_async_engine(settings.DATABASE_URL)
    async with engine.connect() as conn:
        seeded = (await conn.execute(text("select to_regclass('ams_users') is not null"))).scalar_one()
    if not seeded:
        seed.DATABASE_URL = settings.DATABASE_URL
        await seed.seed()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_user_role_assignment_single_holder "
            f"ON ams_user_role_assignments (role) WHERE role IN ({SINGLE_HOLDER_ROLES})"))
    async with async_sessionmaker(engine)() as db:
        if not (await db.execute(select(Department).where(Department.code == "LPM"))).scalar_one_or_none():
            db.add(Department(name="Livestock Production & Management", code="LPM", stream="veterinary"))
        # ams_roles is seeded by migrations (0005 and later), which this bootstrap skips: one system row per UserRole.
        existing = set((await db.execute(select(Role.code))).scalars().all())
        for r in UserRole:
            if r.name not in existing:
                db.add(Role(code=r.name, name=r.value.replace("_", " ").title(), is_system=True))
        # Designations are seeded by migration 0004 (order set by 0068), which this bootstrap skips.
        for order, name in enumerate(("Professor", "Associate Professor", "Assistant Professor"), start=1):
            if not (await db.execute(select(Designation).where(Designation.name == name))).scalar_one_or_none():
                db.add(Designation(name=name, sort_order=order))
        for name, code, level, faculty in PROGRAMMES:
            if not (await db.execute(select(Program).where(Program.code == code))).scalar_one_or_none():
                db.add(Program(name=name, code=code, level=level, faculty=faculty))
        await db.commit()
    # Test-suite prerequisites (Comprehensive Exam / Progress Report / Gradesheet scope rules): every PG/PhD programme
    # has a Veterinary/Fishery faculty, and there are two academic years with two semesters each.
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE ams_programs SET faculty = 'Veterinary' WHERE faculty IS NULL AND level IN ('PG', 'PhD')"))
        if (await conn.execute(text("SELECT count(*) FROM ams_academic_calendars"))).scalar_one() < 2:
            await conn.execute(text("INSERT INTO ams_academic_calendars (id, name, academic_year, start_date, end_date, status, created_at, updated_at) "
                                    "VALUES (gen_random_uuid(), '2025-26', '2025-26', '2025-07-01', '2026-06-30', 'draft', now(), now())"))
        await conn.execute(text("""
            INSERT INTO ams_semesters (id, calendar_id, name, sem_type, start_date, end_date, status, holidays, created_at)
            SELECT gen_random_uuid(), c.id, s.n, s.t, (c.start_date + s.o)::date, (c.start_date + s.o + 180)::date, 'upcoming', '[]', now()
            FROM ams_academic_calendars c CROSS JOIN (VALUES ('Semester I', 'odd', 0), ('Semester II', 'even', 184)) AS s(n, t, o)
            WHERE (SELECT count(*) FROM ams_semesters x WHERE x.calendar_id = c.id) < 2
              AND NOT EXISTS (SELECT 1 FROM ams_semesters x WHERE x.calendar_id = c.id AND x.name = s.n)
        """))
    await engine.dispose()
    subprocess.run([sys.executable, "-m", "alembic", "stamp", "head"], check=True)
    print("local database ready")


if __name__ == "__main__":
    asyncio.run(main())
