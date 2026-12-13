"""Request Tracker API (BUSINESS_LOGIC.md AR): every AMS approval request the caller is part of, by tab, with a
continuous timeline. Read-only — every approve/revert still happens on the workflow's own page.

Visibility: a student sees their own requests; an approver sees requests where they hold or held a stage; the
initiator sees what they started; Super Admin sees everything and Incharge Academic Cell everything in their
programme scope (read-only oversight).

Tabs (per viewer): new = waiting for my action and not yet opened; pending = in progress and waiting for me (opened),
or my own request still moving; approved; revised = returned for correction or resubmitted after a revert;
rejected = final rejection (Migration, Course Withdrawal, faculty removal/membership requests only); history = all.
"""
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import request_tracker as rt
from app.core.dependencies import get_current_user
from app.core.student_scope import INCHARGE_SCOPE_ROLES, incharge_can_access_program, incharge_scopes_held
from app.db.base import get_db
from app.models.request_tracking import RequestView
from app.models.user import User, UserRole

router = APIRouter(prefix="/requests", tags=["Request Tracker"])

TABS = ("new", "pending", "approved", "revised", "rejected", "history")
_STATE_LABEL = {"in_progress": "In progress", "revised": "Returned for revision", "approved": "Approved",
                "rejected": "Rejected", "cancelled": "Cancelled", "withdrawn": "Student withdrawn"}
_ROLE_TOKEN = {rt.DPGS: UserRole.DPGS, rt.LIBRARIAN: UserRole.LIBRARIAN, rt.VC: UserRole.VICE_CHANCELLOR,
               rt.COE: UserRole.CONTROLLER_OF_EXAMINATION, rt.REGISTRAR: UserRole.REGISTRAR, rt.SUPER_ADMIN: UserRole.SUPER_ADMIN}


class _Ctx:
    def __init__(self, user: User, people: dict, seen: set):
        self.user, self.people, self.seen = user, people, seen
        self.role = user.active_role
        self.scopes = incharge_scopes_held(user) if self.role in INCHARGE_SCOPE_ROLES else None

    def student(self, t: rt.Tracked) -> Optional[User]:
        return self.people.get(t.student_id) if t.student_id else None

    def holds(self, t: rt.Tracked) -> bool:
        if self.user.id in t.holder_users and (not t.holder_user_roles or self.role in t.holder_user_roles):
            return True
        for token in t.holder_roles:
            if token == rt.HOD and self.role == UserRole.HOD and self.user.active_department_id:
                dept = t.department_id or (self.student(t).department_id if self.student(t) else None)
                if dept == self.user.active_department_id:
                    return True
            elif token == rt.INCHARGE and self.scopes is not None:
                st = self.student(t)
                if not st or incharge_can_access_program(self.scopes, st.program):
                    return True
            elif _ROLE_TOKEN.get(token) == self.role:
                return True
        return False

    def visible(self, t: rt.Tracked) -> bool:
        if self.role == UserRole.SUPER_ADMIN:
            return True
        if self.role == UserRole.STUDENT:
            return t.student_id == self.user.id
        if self.scopes is not None:
            st = self.student(t)
            if st and incharge_can_access_program(self.scopes, st.program):
                return True
        if t.module == "course_registration":   # BUSINESS_LOGIC.md AV.2: DPGS sees all, an HOD their whole department
            if self.role == UserRole.DPGS:
                return True
            st = self.student(t)
            if self.role == UserRole.HOD and st and self.user.active_department_id and st.department_id == self.user.active_department_id:
                return True
        return self.user.id in t.participants or self.holds(t)

    def oversight(self) -> bool:
        return self.role == UserRole.SUPER_ADMIN or self.scopes is not None

    def tabs(self, t: rt.Tracked) -> set:
        out = {"history"}
        mine = self.user.id in (t.student_id, t.initiator_id)
        if t.state == "in_progress":
            holds = self.holds(t)
            if holds and (t.module, t.id) not in self.seen:
                out.add("new")
            elif holds or mine or self.oversight():
                out.add("pending")
        if t.state == "approved":
            out.add("approved")
        if t.state == "rejected":
            out.add("rejected")
        if t.state == "revised" or (t.state == "in_progress" and t.resubmitted):
            out.add("revised")
        return out


def _name(ctx: "_Ctx", uid) -> Optional[str]:
    u = ctx.people.get(uid)
    # Which External Examiner was selected is known only from the Incharge upwards (the examiner sees their own name).
    if u and u.role == UserRole.EXTERNAL_EXAMINER and u.id != ctx.user.id and ctx.role not in (
            UserRole.SUPER_ADMIN, UserRole.VICE_CHANCELLOR, UserRole.DPGS, *INCHARGE_SCOPE_ROLES):
        return "External Examiner"
    return " ".join(p for p in (u.title, u.full_name) if p) if u else None


async def _context(db: AsyncSession, user: User):
    items = await rt.all_requests(db)
    ids = set()
    for t in items:
        ids |= {t.student_id, t.initiator_id} | t.holder_users | {e.actor_id for e in t.events}
    ids.discard(None)
    people = {u.id: u for u in (await db.execute(select(User).options(selectinload(User.program)).where(User.id.in_(ids)))).scalars().all()} if ids else {}
    seen = {(m, r) for m, r in (await db.execute(select(RequestView.module, RequestView.request_id).where(RequestView.user_id == user.id))).all()}
    for t in items:
        student = people.get(t.student_id)
        if student and student.withdrawn_at and t.state in ("in_progress", "revised"):
            t.state = "withdrawn"      # holders stay, so whoever could see the request still does
    ctx = _Ctx(user, people, seen)
    return [t for t in items if ctx.visible(t)], ctx


def _row(t: rt.Tracked, ctx: _Ctx) -> dict:
    st = ctx.student(t)
    holders = [] if t.state == "withdrawn" else sorted(n for n in (_name(ctx, u) for u in t.holder_users) if n)
    return {
        "module": t.module, "module_label": t.module_label, "id": t.id, "title": t.title,
        "student_name": st.full_name if st else None, "student_roll": st.student_roll if st else None,
        "initiated_by": _name(ctx, t.initiator_id),
        "state": t.state, "state_label": _STATE_LABEL.get(t.state, t.state), "resubmitted": t.resubmitted,
        "current_stage": t.stage_label if t.state == "in_progress" else None,
        "current_holders": holders, "waiting_for_me": t.state == "in_progress" and ctx.holds(t),
        "steps_done": t.steps_done, "steps_total": t.steps_total,
        "steps_left": max(t.steps_total - t.steps_done, 0) if t.state == "in_progress" else 0,
        "updated_at": t.updated_at.isoformat() if t.updated_at else None,
        "href": t.student_href if ctx.role == UserRole.STUDENT else (t.staff_href or t.student_href),
        "tabs": sorted(ctx.tabs(t)),
    }


@router.get("")
async def list_requests(
    tab: Literal["new", "pending", "approved", "revised", "rejected", "history"] = "pending",
    module: Optional[str] = None, q: Optional[str] = None,
    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user),
):
    items, ctx = await _context(db, user)
    rows = [_row(t, ctx) for t in items if (not module or t.module == module)]
    rows = [r for r in rows if tab in r["tabs"]]
    if q and q.strip():
        needle = q.strip().lower()
        rows = [r for r in rows if any(needle in (r[k] or "").lower() for k in ("title", "student_name", "student_roll", "module_label", "initiated_by"))]
    rows.sort(key=lambda r: r["updated_at"] or "", reverse=True)
    return rows


@router.get("/summary")
async def summary(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Counts per tab plus the modules present — for the dashboard card and the tracker's filter."""
    items, ctx = await _context(db, user)
    counts = {tab: 0 for tab in TABS}
    modules = {}
    for t in items:
        modules[t.module] = t.module_label
        for tab in ctx.tabs(t):
            counts[tab] += 1
    # Work for THIS user: requests waiting on them, or (students) returned for correction. Drives the red dots and the dashboard list.
    action = []
    for t in items:
        row = _row(t, ctx)
        if row["waiting_for_me"] or (ctx.role == UserRole.STUDENT and t.state == "revised" and t.student_id == user.id):
            action.append({k: row[k] for k in ("module", "module_label", "id", "title", "student_name", "student_roll", "current_stage", "href", "updated_at")}
                          | {"is_new": "new" in row["tabs"], "returned": t.state == "revised"})
    action.sort(key=lambda r: (not r["is_new"], r["updated_at"] or ""), reverse=False)
    return {"counts": counts, "action": action[:100], "action_total": len(action),
            "modules": [{"key": k, "label": v} for k, v in sorted(modules.items(), key=lambda kv: kv[1])]}


@router.get("/{module}/{request_id}")
async def get_request(module: str, request_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """One request's continuous timeline. Opening it marks it seen for this user (New -> Pending)."""
    items, ctx = await _context(db, user)
    t = next((x for x in items if x.module == module and x.id == request_id), None)
    if not t:
        raise HTTPException(404, "Request not found.")
    await db.execute(insert(RequestView).values(user_id=user.id, module=module, request_id=request_id)
                     .on_conflict_do_nothing(constraint="uq_request_view"))
    await db.commit()
    row = _row(t, ctx)
    row["timeline"] = [{
        "at": e.at.isoformat() if e.at else None, "action": e.action, "stage": e.label,
        "by": _name(ctx, e.actor_id), "remark": e.remark,
    } for e in t.events]
    return row
