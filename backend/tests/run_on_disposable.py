"""Run a standalone test module that targets the CONFIGURED database (the legacy AMS / SAP Phase 1 suites) against a DISPOSABLE clone instead.

    cd backend && ./.venv/Scripts/python.exe -m tests.run_on_disposable tests.test_sap_auth

`tests/sap_harness.py` clones the local development schema into a dedicated, loopback-only `ams_sap_test_*` database, brings the clone to the
repository's migration head with Alembic (so the clone has every migration even when the development database has not been migrated yet) and
points the application at it. This runner then executes the named module inside that process and drops the clone afterwards. The development
database is only ever the read-only template of the clone: nothing is written to it and it is never migrated."""
import asyncio
import runpy
import sys

from tests.sap_harness import *  # noqa: F401,F403  (creates + verifies the disposable database and points the application at it)
from tests import sap_harness as H

if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m tests.run_on_disposable <tests.module_name>")
    code = 0
    print(f"running {sys.argv[1]} on the disposable database {H.TEST_DB}")
    try:
        runpy.run_module(sys.argv[1], run_name="__main__")
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    finally:
        try:
            asyncio.run(H.drop_test_database())
            print("disposable database dropped:", H.TEST_DB)
        except Exception as exc:  # noqa: BLE001
            print("could not drop the disposable database now (the exit hook will retry):", type(exc).__name__)
    sys.exit(code)
