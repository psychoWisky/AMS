"""Database-resident environment marker for SAP.

WHY: a PostgreSQL trigger cannot know the application's environment by itself. A connection startup parameter or `SET` value is supplied by
the application/session (a pooler may drop it, and any session may set it), so it is NOT trusted. Instead the database carries its own
marker row (`ams_sap_environment`, migration 0059) that the SAP integrity triggers read: simulated payments are accepted ONLY when the
marker says `development` or `test`. A missing, `pilot`, `production`, `staging`… marker refuses them (fail closed).

The marker is written once by the migration from the normalised `ENVIRONMENT` in effect when the migration is applied (the migration
refuses to run without a valid `ENVIRONMENT`) and is protected by a trigger: it changes only inside a transaction that sets
`sap.allow_env_change = 'on'` (an explicit operator action, see `set_marker`).

LIMITATION (stated, not hidden): this is protection against misconfiguration and against ordinary application/session behaviour. A
database role that may UPDATE tables and SET that transaction-local flag can still change the marker; PostgreSQL privileges, not this
code, are the boundary against a malicious privileged operator.

At application startup `verify_database_environment()` compares the marker with `settings.ENVIRONMENT` and refuses to start on any
disagreement, so a production application can never run against a development-marked database or vice versa."""
import logging
from typing import Optional

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.config import ENVIRONMENTS, settings

logger = logging.getLogger("sap.environment")


async def read_marker(conn) -> Optional[str]:
    """The database's environment marker, or None when the SAP schema (or the marker) is not present."""
    try:
        return (await conn.execute(text("SELECT value FROM ams_sap_environment WHERE singleton"))).scalar_one_or_none()
    except DBAPIError:
        return None


async def verify_database_environment(engine=None, *, require_marker: bool = False) -> str:
    """Refuse to start on a mismatch. Returns 'ok', or 'absent' when the SAP schema is not installed (SAP is then unusable anyway).
    With `require_marker=True` (the API and the workers pass it outside development/test) an ABSENT marker is refused too: a production
    process must never run against a database that cannot say which environment it belongs to - apply the migrations first."""
    from app.db.base import engine as default_engine
    eng = engine or default_engine
    async with eng.connect() as conn:
        marker = await read_marker(conn)
        await conn.rollback()
    if marker is None and require_marker:
        raise RuntimeError("The database has no SAP environment marker (migration 0059 not applied?). Refusing to start outside development/test: "
                           "apply the migrations with ENVIRONMENT set correctly, then start the process.")
    if marker is None:
        logger.warning("SAP environment marker is absent (SAP migrations not applied?); simulated payments are refused by default.")
        return "absent"
    if marker != settings.ENVIRONMENT:
        raise RuntimeError(f"The database is marked for the '{marker}' environment but the application runs as '{settings.ENVIRONMENT}'. "
                           "Refusing to start: point the application at the right database or have an operator correct the marker.")
    return "ok"


async def set_marker(conn, value: str) -> None:
    """Operator procedure (never called by the application): change the marker inside the caller's transaction."""
    value = (value or "").strip().lower()
    if value not in ENVIRONMENTS:
        raise ValueError("Unknown environment.")
    await conn.execute(text("SELECT set_config('sap.allow_env_change', 'on', true)"))
    await conn.execute(text("UPDATE ams_sap_environment SET value = :v, set_at = now() WHERE singleton"), {"v": value})
