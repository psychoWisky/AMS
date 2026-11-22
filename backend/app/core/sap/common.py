"""Small shared helpers for SAP endpoints/services."""
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

_INTEGRITY_RE = re.compile(r"SAP integrity:\s*(.+)")


def now() -> datetime:
    return datetime.now(timezone.utc)


def need_remark(remark: Optional[str], what: str = "A remark") -> str:
    """Mandatory, non-blank remark (whitespace-only is rejected). Returns the stripped text."""
    r = (remark or "").strip()
    if not r:
        raise HTTPException(422, f"{what} is required.")
    return r


def friendly_integrity_message(exc: BaseException) -> str:
    text = str(getattr(exc, "orig", exc))
    m = _INTEGRITY_RE.search(text)
    if m:
        return m.group(1).splitlines()[0].strip()
    if "duplicate key" in text or "unique constraint" in text:
        return "A conflicting record already exists (duplicate or concurrent request)."
    return "The request conflicts with the current state of the records."


@asynccontextmanager
async def sap_txn(db: AsyncSession):
    """Maps database integrity failures (unique indexes, the 0058 integrity triggers, deferred constraint triggers that fire at COMMIT)
    to a clean 409 and rolls the transaction back. Wrap the service call AND the commit."""
    try:
        yield
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, friendly_integrity_message(exc))
    except DBAPIError as exc:
        await db.rollback()
        if "SAP integrity" in str(exc):
            raise HTTPException(409, friendly_integrity_message(exc))
        raise
    except BaseException:
        await db.rollback()
        raise
