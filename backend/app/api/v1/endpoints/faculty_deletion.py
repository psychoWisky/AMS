"""Faculty deletion requests: HOD requests, Super Admin decides (BUSINESS_LOGIC.md AO).

HOD (active session, own department only) files a request with a mandatory reason for an active faculty member
of that department, and may cancel it while pending. Every active Super Admin gets an in-app notification. The
Super Admin reviews the reason and the dependency alerts (`GET /auth/users/{id}/removal-impact`) and decides:
deactivate, delete (same safeguards as the Users page) or reject (remark required). The HOD is notified of the
outcome in-app.
"""
from datetime import datetime, timezone
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.dependencies import require_roles
from app.core.faculty_scope import faculty_department_ids
from app.core.super_admin_guard import active_super_admin_clause
from app.core.user_removal import deactivate_user, hard_delete_user
from app.db.base import get_db
from app.models.audit import AuditLog, Notification
from app.models.faculty_deletion import FacultyDeletionRequest
from app.models.user import User, UserRole

router = APIRouter(prefix="/faculty-deletion-requests", tags=["Faculty Deletion Requests"])


class RequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    faculty_id: UUID
    reason: str


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["deactivate", "delete", "reject"]
    remark: Optional[str] = None


def _row(r: FacultyDeletionRequest) -> dict:
    return {
        "id": str(r.id), "faculty_id": str(r.faculty_id) if r.faculty_id else None,
        "faculty_name": r.faculty_name_snapshot, "faculty_email": r.faculty_email_snapshot,
        "department_name": r.department.name if r.department else None,
        "requested_by": r.requester.full_name if r.requester else None,
        "reason": r.reason, "status": r.status, "decision": r.decision, "decision_remark": r.decision_remark,
        "decided_by": r.decider.full_name if r.decider else None,
        "decided_at": r.decided_at.isoformat() if r.decided_at else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


_LOAD = (selectinload(FacultyDeletionRequest.department), selectinload(FacultyDeletionRequest.requester), selectinload(FacultyDeletionRequest.decider))


async def _get(db: AsyncSession, request_id: UUID) -> FacultyDeletionRequest:
    r = (await db.execute(
        select(FacultyDeletionRequest).options(*_LOAD).where(FacultyDeletionRequest.id == request_id).with_for_update(of=FacultyDeletionRequest)
    )).scalar_one_or_none()
    if not r:
        raise HTTPException(404, "Request not found.")
    return r


@router.post("", status_code=201)
async def create_request(body: RequestIn, db: AsyncSession = Depends(get_db), hod: User = Depends(require_roles(UserRole.HOD))):
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(400, "Enter the reason for removing this faculty member.")
    if not hod.active_department_id:
        raise HTTPException(403, "Your HOD session has no department.")
    if body.faculty_id == hod.id:
        raise HTTPException(400, "You cannot request your own removal.")
    # Same 404 for "no such user" and "not a faculty member of your department" — never reveals other departments.
    if hod.active_department_id not in await faculty_department_ids(body.faculty_id, db):
        raise HTTPException(404, "Faculty member not found in your department.")
    faculty = await db.get(User, body.faculty_id)
    r = FacultyDeletionRequest(
        faculty_id=faculty.id, faculty_name_snapshot=faculty.full_name, faculty_email_snapshot=faculty.email,
        department_id=hod.active_department_id, requested_by=hod.id, reason=reason, status="pending",
    )
    db.add(r)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "A removal request for this faculty member is already pending.")
    admins = (await db.execute(select(User.id).where(active_super_admin_clause()))).scalars().all()
    for admin_id in admins:
        db.add(Notification(
            user_id=admin_id, type="workflow", title="Faculty deletion request",
            message=f"{hod.full_name} (HOD) requested removal of {faculty.full_name}: {reason}",
            entity_type="faculty_deletion_request", entity_id=str(r.id),
        ))
    await db.commit()
    return {"id": str(r.id), "message": "Removal request sent to the Super Admin."}


@router.get("")
async def list_requests(
    status: Optional[str] = None, db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(UserRole.HOD, UserRole.SUPER_ADMIN)),
):
    """HOD: requests for their active department. Super Admin: all (optionally by status)."""
    q = select(FacultyDeletionRequest).options(*_LOAD).order_by(FacultyDeletionRequest.created_at.desc())
    if user.active_role == UserRole.HOD:
        if not user.active_department_id:
            return []
        q = q.where(FacultyDeletionRequest.department_id == user.active_department_id)
    if status:
        q = q.where(FacultyDeletionRequest.status == status)
    return [_row(r) for r in (await db.execute(q.limit(500))).scalars().all()]


@router.post("/{request_id}/cancel")
async def cancel_request(request_id: UUID, db: AsyncSession = Depends(get_db), hod: User = Depends(require_roles(UserRole.HOD))):
    r = await _get(db, request_id)
    if r.department_id != hod.active_department_id:
        raise HTTPException(404, "Request not found.")
    if r.status != "pending":
        raise HTTPException(400, "Only a pending request can be cancelled.")
    r.status = "cancelled"
    r.decided_by, r.decided_at = hod.id, datetime.now(timezone.utc)
    await db.commit()
    return {"message": "Request cancelled."}


@router.post("/{request_id}/decide")
async def decide_request(
    request_id: UUID, body: DecisionIn, request: Request, db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles(UserRole.SUPER_ADMIN)),
):
    r = await _get(db, request_id)
    if r.status != "pending":
        raise HTTPException(400, "This request has already been decided.")
    remark = (body.remark or "").strip() or None
    if body.action == "reject":
        if not remark:
            raise HTTPException(400, "A remark is required when rejecting a request.")
        r.status = "rejected"
    else:
        if not r.faculty_id:
            raise HTTPException(400, "This account no longer exists.")
        faculty_id = r.faculty_id
        if body.action == "deactivate":
            await deactivate_user(db, faculty_id, admin)
            db.add(AuditLog(user_id=admin.id, action="user.deactivate", entity_type="user", entity_id=str(faculty_id),
                            metadata_={"faculty_deletion_request": str(r.id)}, role_context=admin.active_role.value))
        else:
            await hard_delete_user(db, faculty_id, admin, request, reason=f"faculty deletion request {r.id}")
        r.status, r.decision = "approved", ("deactivated" if body.action == "deactivate" else "deleted")
    r.decision_remark, r.decided_by, r.decided_at = remark, admin.id, datetime.now(timezone.utc)
    if r.requested_by:
        outcome = {"rejected": "was rejected", "deactivated": "was approved — the account was deactivated",
                   "deleted": "was approved — the account was deleted"}[r.decision or r.status]
        db.add(Notification(
            user_id=r.requested_by, type="workflow", title="Faculty deletion request decided",
            message=f"Your request to remove {r.faculty_name_snapshot} {outcome}." + (f" Remark: {remark}" if remark else ""),
            entity_type="faculty_deletion_request", entity_id=str(r.id),
        ))
    await db.commit()
    return _row(await _get(db, request_id))
