"""Add faculty from another College/Outstation to an HOD's department (and remove them again), approved by a Super
Admin (BUSINESS_LOGIC.md AP).

* A faculty member's College/Outstation = the College(s) their HOME department (`User.department_id`) is mapped to
  (one per department, confirmed), else the College on their profile. The HOD's College = the College(s) of the
  HOD's active department, else the HOD's profile College.
* Candidates: active faculty (hold a FACULTY assignment), not the HOD, not already FACULTY in the HOD's department,
  whose College is known and different from the HOD's. Filterable by College, home Department and a search term.
* `add` approved -> FACULTY `UserRoleAssignment` in the HOD's department (reached via Switch Role). `remove` (only for
  someone whose home department is elsewhere) approved -> that assignment deleted, after the department's current-work
  check. In-app notifications: Super Admins on a request; HOD and faculty member on the decision.
"""
from datetime import datetime, timezone
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.dependencies import require_roles
from app.core.faculty_scope import faculty_department_ids
from app.core.role_exclusivity import assert_role_compatible
from app.core.super_admin_guard import active_super_admin_clause
from app.core.user_removal import blocking_in_department
from app.db.base import get_db
from app.models.audit import Notification
from app.models.faculty_membership import FacultyMembershipRequest
from app.models.user import College, Department, DepartmentCollege, User, UserRole, UserRoleAssignment

router = APIRouter(prefix="/faculty-membership", tags=["Faculty Membership"])


class RequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["add", "remove"]
    faculty_id: UUID
    remark: str


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["approve", "reject"]
    remark: Optional[str] = None


async def _department_colleges(db: AsyncSession, department_id: Optional[UUID]) -> dict[UUID, str]:
    if not department_id:
        return {}
    rows = (await db.execute(
        select(College.id, College.name).join(DepartmentCollege, DepartmentCollege.college_id == College.id)
        .where(DepartmentCollege.department_id == department_id)
    )).all()
    return {i: n for i, n in rows}


async def _home_colleges(db: AsyncSession, u: User) -> dict[UUID, str]:
    found = await _department_colleges(db, u.department_id)
    if not found and u.college_id:
        c = await db.get(College, u.college_id)
        found = {c.id: c.name} if c else {}
    return found


async def _hod_colleges(db: AsyncSession, hod: User) -> dict[UUID, str]:
    found = await _department_colleges(db, hod.active_department_id)
    if not found and hod.college_id:
        c = await db.get(College, hod.college_id)
        found = {c.id: c.name} if c else {}
    if not found:
        raise HTTPException(400, "Your department is not mapped to a College/Outstation yet. Ask the Super Admin to map it in Administration.")
    return found


def _require_hod_department(hod: User) -> UUID:
    if not hod.active_department_id:
        raise HTTPException(403, "Your HOD session has no department.")
    return hod.active_department_id


async def _notify(db: AsyncSession, user_ids, title: str, message: str, request_id) -> None:
    for uid in user_ids:
        db.add(Notification(user_id=uid, type="workflow", title=title, message=message,
                            entity_type="faculty_membership_request", entity_id=str(request_id)))


@router.get("/candidates")
async def list_candidates(
    college_id: Optional[UUID] = None, department_id: Optional[UUID] = None, q: Optional[str] = None,
    db: AsyncSession = Depends(get_db), hod: User = Depends(require_roles(UserRole.HOD)),
):
    my_dept = _require_hod_department(hod)
    hod_colleges = await _hod_colleges(db, hod)
    stmt = (
        select(User).join(UserRoleAssignment, UserRoleAssignment.user_id == User.id)
        .options(selectinload(User.department))
        .where(User.is_active == True, UserRoleAssignment.role == UserRole.FACULTY, User.id != hod.id)  # noqa: E712
        .where(~User.id.in_(select(UserRoleAssignment.user_id).where(
            UserRoleAssignment.role == UserRole.FACULTY, UserRoleAssignment.department_id == my_dept)))
        .distinct().order_by(User.first_name, User.last_name)
    )
    if department_id:
        stmt = stmt.where(User.department_id == department_id)
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(func.concat(User.first_name, " ", User.last_name).ilike(like), User.email.ilike(like), User.employee_id.ilike(like)))
    pending = set((await db.execute(select(FacultyMembershipRequest.faculty_id).where(
        FacultyMembershipRequest.department_id == my_dept, FacultyMembershipRequest.status == "pending"))).scalars().all())
    out = []
    for u in (await db.execute(stmt.limit(500))).scalars().all():
        colleges = await _home_colleges(db, u)
        if not colleges or set(colleges) & set(hod_colleges):
            continue   # unknown College, or the same College/Outstation as the HOD
        if college_id and college_id not in colleges:
            continue
        out.append({
            "id": str(u.id), "name": " ".join(p for p in (u.title, u.full_name) if p), "email": u.email,
            "employee_id": u.employee_id, "designation": u.designation,
            "department_name": u.department.name if u.department else None,
            "college_name": ", ".join(sorted(colleges.values())), "request_pending": u.id in pending,
        })
    return out[:200]


def _row(r: FacultyMembershipRequest, colleges: str | None = None) -> dict:
    f = r.faculty
    return {
        "id": str(r.id), "kind": r.kind, "faculty_id": str(r.faculty_id),
        "faculty_name": f.full_name if f else None, "faculty_email": f.email if f else None,
        "faculty_designation": f.designation if f else None,
        "faculty_home_department": f.department.name if f and f.department else None,
        "faculty_home_college": colleges,
        "department_name": r.department.name if r.department else None,
        "requested_by": r.requester.full_name if r.requester else None,
        "remark": r.remark, "status": r.status, "decision_remark": r.decision_remark,
        "decided_by": r.decider.full_name if r.decider else None,
        "decided_at": r.decided_at.isoformat() if r.decided_at else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


_LOAD = (selectinload(FacultyMembershipRequest.faculty).selectinload(User.department), selectinload(FacultyMembershipRequest.department),
         selectinload(FacultyMembershipRequest.requester), selectinload(FacultyMembershipRequest.decider))


async def _get(db: AsyncSession, request_id: UUID) -> FacultyMembershipRequest:
    r = (await db.execute(select(FacultyMembershipRequest).options(*_LOAD).where(FacultyMembershipRequest.id == request_id)
                          .with_for_update(of=FacultyMembershipRequest))).scalar_one_or_none()
    if not r:
        raise HTTPException(404, "Request not found.")
    return r


async def _validate_add(db: AsyncSession, target: Optional[User], department_id: UUID, hod_colleges: dict) -> User:
    if not target or not target.is_active or not await faculty_department_ids(target.id, db):
        raise HTTPException(404, "Faculty member not found.")
    if department_id in await faculty_department_ids(target.id, db):
        raise HTTPException(409, "This faculty member is already in the department.")
    colleges = await _home_colleges(db, target)
    # hod_colleges may be empty only at decision time if a mapping was removed meanwhile; the request-time check held.
    if not colleges or set(colleges) & set(hod_colleges):
        raise HTTPException(400, "Only faculty from a different College/Outstation can be added this way.")
    return target


@router.post("/requests", status_code=201)
async def create_request(body: RequestIn, db: AsyncSession = Depends(get_db), hod: User = Depends(require_roles(UserRole.HOD))):
    my_dept = _require_hod_department(hod)
    remark = body.remark.strip()
    if not remark:
        raise HTTPException(400, "Enter a remark for the Super Admin.")
    if body.faculty_id == hod.id:
        raise HTTPException(400, "You cannot add or remove yourself.")
    target = await db.get(User, body.faculty_id)
    if body.kind == "add":
        await _validate_add(db, target, my_dept, await _hod_colleges(db, hod))
    else:
        if not target or my_dept not in await faculty_department_ids(target.id, db):
            raise HTTPException(404, "Faculty member not found in your department.")
        if target.department_id == my_dept:
            raise HTTPException(400, "This is your department's own faculty member — use Request removal (account) instead.")
    r = FacultyMembershipRequest(kind=body.kind, faculty_id=target.id, department_id=my_dept, requested_by=hod.id, remark=remark, status="pending")
    db.add(r)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "A request for this faculty member is already pending.")
    dept = await db.get(Department, my_dept)
    verb = "add" if body.kind == "add" else "remove"
    await _notify(db, (await db.execute(select(User.id).where(active_super_admin_clause()))).scalars().all(),
                  "Faculty membership request",
                  f"{hod.full_name} (HOD, {dept.name}) requested to {verb} {target.full_name} {'to' if verb == 'add' else 'from'} the department: {remark}", r.id)
    await db.commit()
    return {"id": str(r.id), "message": "Request sent to the Super Admin."}


@router.get("/requests")
async def list_requests(
    status: Optional[str] = None, db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(UserRole.HOD, UserRole.SUPER_ADMIN)),
):
    stmt = select(FacultyMembershipRequest).options(*_LOAD).order_by(FacultyMembershipRequest.created_at.desc())
    if user.active_role == UserRole.HOD:
        if not user.active_department_id:
            return []
        stmt = stmt.where(FacultyMembershipRequest.department_id == user.active_department_id)
    if status:
        stmt = stmt.where(FacultyMembershipRequest.status == status)
    out = []
    for r in (await db.execute(stmt.limit(500))).scalars().all():
        colleges = await _home_colleges(db, r.faculty) if r.faculty else {}
        out.append(_row(r, ", ".join(sorted(colleges.values())) or None))
    return out


@router.post("/requests/{request_id}/cancel")
async def cancel_request(request_id: UUID, db: AsyncSession = Depends(get_db), hod: User = Depends(require_roles(UserRole.HOD))):
    r = await _get(db, request_id)
    if r.department_id != hod.active_department_id:
        raise HTTPException(404, "Request not found.")
    if r.status != "pending":
        raise HTTPException(400, "Only a pending request can be cancelled.")
    r.status, r.decided_by, r.decided_at = "cancelled", hod.id, datetime.now(timezone.utc)
    await db.commit()
    return {"message": "Request cancelled."}


@router.post("/requests/{request_id}/decide")
async def decide_request(
    request_id: UUID, body: DecisionIn, db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles(UserRole.SUPER_ADMIN)),
):
    r = await _get(db, request_id)
    if r.status != "pending":
        raise HTTPException(400, "This request has already been decided.")
    remark = (body.remark or "").strip() or None
    dept_name = r.department.name if r.department else "the department"
    if body.action == "reject":
        if not remark:
            raise HTTPException(400, "A remark is required when rejecting a request.")
        r.status = "rejected"
        outcome = "was rejected"
    elif r.kind == "add":
        hod_colleges = await _department_colleges(db, r.department_id)
        await _validate_add(db, r.faculty, r.department_id, hod_colleges)
        await assert_role_compatible(db, r.faculty_id, UserRole.FACULTY)
        db.add(UserRoleAssignment(user_id=r.faculty_id, role=UserRole.FACULTY, department_id=r.department_id, assigned_by=admin.id))
        r.status, outcome = "approved", "was approved"
        await _notify(db, [r.faculty_id], "Added to a department",
                      f"You were added as Faculty in {dept_name}. Use Switch Role to work in that department.", r.id)
    else:
        blocking = await blocking_in_department(db, r.faculty_id, r.department_id)
        if blocking:
            raise HTTPException(409, "Cannot remove: reassign this person's current work in the department first — "
                                + "; ".join(f"{b['label']} ({b['count']})" for b in blocking) + ".")
        await db.execute(delete(UserRoleAssignment).where(
            UserRoleAssignment.user_id == r.faculty_id, UserRoleAssignment.role == UserRole.FACULTY,
            UserRoleAssignment.department_id == r.department_id))
        r.status, outcome = "approved", "was approved"
        await _notify(db, [r.faculty_id], "Removed from a department", f"Your Faculty role in {dept_name} was removed.", r.id)
    r.decision_remark, r.decided_by, r.decided_at = remark, admin.id, datetime.now(timezone.utc)
    if r.requested_by:
        name = r.faculty.full_name if r.faculty else "the faculty member"
        await _notify(db, [r.requested_by], "Faculty membership request decided",
                      f"Your request to {r.kind} {name} {outcome}." + (f" Remark: {remark}" if remark else ""), r.id)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "This faculty member already holds that role; nothing was changed.")
    return _row(await _get(db, request_id))
