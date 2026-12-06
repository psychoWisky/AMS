"""SAP Phase 1 — the minimal authenticated SAP routes that exist to prove portal separation. No SAP business
functionality lives here (that belongs to later phases). Each route depends on an explicit SAP dependency from
app.core.dependencies — the frontend route guards are UX only."""
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import require_sap_admin, require_sap_student
from app.core.sap import repeat
from app.db.base import get_db
from app.models.user import User

router = APIRouter(prefix="/sap", tags=["SAP Portal"])


@router.get("/admin/overview")
async def admin_overview(user: User = Depends(require_sap_admin)):
    return {"portal": "admin", "user_id": str(user.id), "full_name": user.full_name}


@router.get("/student/overview")
async def student_overview(db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    return {"portal": "student", "user_id": str(user.id), "full_name": user.full_name, "student_roll": user.student_roll, "repeat_placement": await repeat.student_view(db, user.id)}
