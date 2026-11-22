"""One place that writes SAP audit entries (`ams_audit_logs`, action prefix `sap.`). Never put secrets or raw gateway payloads here."""
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog


def clean(v: Any) -> Any:
    if isinstance(v, (uuid.UUID, Decimal)):
        return str(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, dict):
        return {str(k): clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [clean(x) for x in v]
    return v


def audit(db: AsyncSession, actor, action: str, entity_type: str, entity_id, *, old: Optional[dict] = None,
          new: Optional[dict] = None, meta: Optional[dict] = None, actor_kind: Optional[str] = None) -> None:
    role = getattr(getattr(actor, "active_role", None), "name", None)
    uid = actor if isinstance(actor, uuid.UUID) else getattr(actor, "id", None)   # a user object, or just its id
    db.add(AuditLog(
        user_id=uid, action=f"sap.{action}", entity_type=entity_type, entity_id=str(entity_id),
        old_value=clean(old) if old is not None else None, new_value=clean(new) if new is not None else None,
        metadata_=clean(meta) if meta is not None else None, role_context=actor_kind or role or "SYSTEM",
    ))
