"""Revised Requests — post-approval revisions of a Synopsis, PPW or Advisory Committee (BUSINESS_LOGIC.md AS).

Start: Synopsis / PPW by the STUDENT; Advisory Committee by the student's department HOD or the committee's accepted
Major Advisor. Every start needs a reason and a proceeding PDF. The proceeding is approved Major Advisor -> HOD ->
Incharge Academic Cell (the starter's own step counts as done); any of them may revert it with a remark, after which
the starter uploads a corrected proceeding. Once the Incharge approves, the changes are made (student: Synopsis/PPW;
MA/HOD: committee) and the revised version goes through the ORIGINAL approval chain. Only the Super Admin sees the
previously approved version (`snapshot` / the superseded Synopsis row).
"""
import secrets
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.endpoints.thesis import _validate_pdf_upload
from app.core import revisions as rv
from app.core.config import settings
from app.core.dependencies import get_current_user, require_roles
from app.core.request_tracker import log_event
from app.core.student_scope import INCHARGE_SCOPE_ROLES, incharge_can_access_program, incharge_scopes_held, resolve_student_department_id, resolve_student_program
from app.db.base import get_db
from app.models.ppw import Ppw
from app.models.research import AdvisoryCommittee, CommitteeMember
from app.models.revision import RevisionProceeding, RevisionRequest
from app.models.synopsis import Synopsis
from app.models.user import User, UserRole

router = APIRouter(prefix="/revisions", tags=["Revised Requests"])

_MODULE_LABEL = {"synopsis": "Synopsis", "ppw": "PPW", "advisory_committee": "Advisory Committee"}
_SYNOPSIS_COPY = ("title", "intro_objectives", "work_resume", "technical_programme", "collaboration", "tentative_budget", "bibliography")
_COMMITTEE_ACTORS = (UserRole.FACULTY, UserRole.HOD)
_PREFIX = {"ma_pending": "ma", "hod_pending": "hod", "incharge_pending": "incharge"}


def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt else None


class RevertIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    remark: str


def _dir(rev_id) -> Path:
    return Path(settings.UPLOAD_DIR) / "revisions" / str(rev_id)


async def _store_proceeding(db: AsyncSession, rev: RevisionRequest, file: UploadFile, user: User) -> None:
    data, digest = await _validate_pdf_upload(file)
    name = f"{secrets.token_hex(16)}.pdf"
    _dir(rev.id).mkdir(parents=True, exist_ok=True)
    (_dir(rev.id) / name).write_bytes(data)
    version = max((p.version_number for p in rev.proceedings), default=0) + 1
    db.add(RevisionProceeding(revision_id=rev.id, version_number=version, original_filename=(file.filename or "proceeding.pdf")[:255],
                              stored_filename=name, size_bytes=len(data), sha256=digest, uploaded_by=user.id))


async def _major_advisor_id(db: AsyncSession, student_id: UUID) -> Optional[UUID]:
    return (await db.execute(select(CommitteeMember.faculty_id).join(AdvisoryCommittee, AdvisoryCommittee.id == CommitteeMember.committee_id)
                             .where(AdvisoryCommittee.student_id == student_id, CommitteeMember.role == "major_advisor",
                                    CommitteeMember.accepted == True))).scalar_one_or_none()  # noqa: E712


async def _is_student_hod(db: AsyncSession, user: User, student_id: UUID) -> bool:
    return user.active_role == UserRole.HOD and user.active_department_id is not None and \
        await resolve_student_department_id(student_id, db) == user.active_department_id


async def _in_incharge_scope(db: AsyncSession, user: User, student_id: UUID) -> bool:
    return user.active_role in INCHARGE_SCOPE_ROLES and incharge_can_access_program(incharge_scopes_held(user), await resolve_student_program(student_id, db))


async def _my_step(db: AsyncSession, rev: RevisionRequest, user: User) -> bool:
    if rev.status == "ma_pending":
        return user.active_role in _COMMITTEE_ACTORS and user.id == await _major_advisor_id(db, rev.student_id)
    if rev.status == "hod_pending":
        return await _is_student_hod(db, user, rev.student_id)
    if rev.status == "incharge_pending":
        return await _in_incharge_scope(db, user, rev.student_id)
    return False


async def _can_view(db: AsyncSession, rev: RevisionRequest, user: User) -> bool:
    if user.active_role in (UserRole.SUPER_ADMIN, UserRole.DPGS, UserRole.VICE_CHANCELLOR):
        return True
    if user.active_role == UserRole.STUDENT:
        return user.id == rev.student_id
    if user.id == rev.initiated_by or await _is_student_hod(db, user, rev.student_id) or await _in_incharge_scope(db, user, rev.student_id):
        return True
    return (await db.execute(select(CommitteeMember.id).join(AdvisoryCommittee, AdvisoryCommittee.id == CommitteeMember.committee_id)
                             .where(AdvisoryCommittee.student_id == rev.student_id, CommitteeMember.faculty_id == user.id).limit(1))).scalar_one_or_none() is not None


async def _row(db: AsyncSession, rev: RevisionRequest, user: User) -> dict:
    student = await db.get(User, rev.student_id)
    people = {u.id: u.full_name for u in (await db.execute(select(User).where(User.id.in_(
        [x for x in (rev.initiated_by, rev.ma_approved_by, rev.hod_approved_by, rev.incharge_approved_by, rev.reverted_by) if x])))).scalars().all()}
    out = {
        "id": str(rev.id), "module": rev.module, "module_label": _MODULE_LABEL[rev.module], "revision_number": rev.revision_number,
        "title": f"{_MODULE_LABEL[rev.module]} — Revision {rev.revision_number}",
        "target_id": str(rev.target_id), "new_target_id": str(rev.new_target_id) if rev.new_target_id else None,
        "student_name": student.full_name if student else None, "student_roll": student.student_roll if student else None,
        "initiated_by": people.get(rev.initiated_by), "initiator_role": rev.initiator_role, "reason": rev.reason,
        "status": rev.status, "status_label": rv.STATUS_LABEL.get(rev.status, rev.status),
        "waiting_for": rv.STEP_LABEL.get(rev.status),
        "steps": [{"label": rv.STEP_LABEL[s], "skipped": rv._SKIP_FOR.get(rev.initiator_role) == s,
                   "approved_by": people.get(getattr(rev, f"{_PREFIX[s]}_approved_by")),
                   "approved_at": _iso(getattr(rev, f"{_PREFIX[s]}_approved_at"))} for s in rv.STEP_ORDER],
        "reverted_by": people.get(rev.reverted_by), "reverted_at": rev.reverted_at.isoformat() if rev.reverted_at else None,
        "revert_remark": rev.revert_remark,
        "proceedings": [{"id": str(p.id), "version": p.version_number, "filename": p.original_filename,
                         "uploaded_at": p.uploaded_at.isoformat() if p.uploaded_at else None} for p in rev.proceedings],
        "can_act": await _my_step(db, rev, user),
        "can_reupload": rev.status == "reverted" and user.id == rev.initiated_by,
        "can_cancel": rev.status in ("ma_pending", "hod_pending", "incharge_pending", "reverted") and user.id == rev.initiated_by,
        "created_at": rev.created_at.isoformat() if rev.created_at else None,
        "completed_at": rev.completed_at.isoformat() if rev.completed_at else None,
    }
    if user.active_role == UserRole.SUPER_ADMIN:
        out["previous_version"] = rev.snapshot   # the previously approved version — Super Admin only (AS.4)
    return out


async def _load(db: AsyncSession, rev_id: UUID) -> RevisionRequest:
    rev = (await db.execute(select(RevisionRequest).options(selectinload(RevisionRequest.proceedings))
                            .where(RevisionRequest.id == rev_id).execution_options(populate_existing=True))).scalar_one_or_none()
    if not rev:
        raise HTTPException(404, "Revision not found.")
    return rev


@router.post("", status_code=201)
async def start_revision(
    module: Literal["synopsis", "ppw", "advisory_committee"] = Form(...), target_id: UUID = Form(...), reason: str = Form(...),
    file: UploadFile = File(...), db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user),
):
    reason = reason.strip()
    if not reason:
        raise HTTPException(400, "Enter the reason for the revision.")
    if module == "synopsis":
        s = await db.get(Synopsis, target_id)
        if not s or user.active_role != UserRole.STUDENT or s.student_id != user.id:
            raise HTTPException(404, "Synopsis not found.")
        newer = (await db.execute(select(Synopsis.id).where(Synopsis.student_id == user.id, Synopsis.parent_synopsis_id == s.id))).first()
        if s.status != "approved" or newer:
            raise HTTPException(400, "Only your latest approved Synopsis can be revised.")
        student_id, role = user.id, "student"
    elif module == "ppw":
        p = await db.get(Ppw, target_id)
        if not p or user.active_role != UserRole.STUDENT or p.student_id != user.id:
            raise HTTPException(404, "PPW not found.")
        if p.status != "dpgs_approved":
            raise HTTPException(400, "Only an approved PPW can be revised.")
        student_id, role = user.id, "student"
    else:
        c = await db.get(AdvisoryCommittee, target_id)
        if not c:
            raise HTTPException(404, "Committee not found.")
        student_id = c.student_id
        if await _is_student_hod(db, user, student_id):
            role = "hod"
        elif user.active_role in _COMMITTEE_ACTORS and user.id == await _major_advisor_id(db, student_id):
            role = "major_advisor"
        else:
            raise HTTPException(403, "Only the student's HOD or Major Advisor can request a committee revision.")
        if c.status not in ("dpgs_approved", "hod_approved"):
            raise HTTPException(400, "Only an approved Advisory Committee can be revised.")
    if await rv.open_revision(db, module, target_id):
        raise HTTPException(409, "A revision of this is already in progress.")
    rev = RevisionRequest(module=module, target_id=target_id, student_id=student_id, initiated_by=user.id, initiator_role=role,
                          reason=reason, status=rv.first_step(role), revision_number=await rv.next_revision_number(db, module, student_id))
    db.add(rev)
    await db.flush()
    await db.refresh(rev, attribute_names=["proceedings"])
    await _store_proceeding(db, rev, file, user)
    log_event(db, "revision", rev.id, "submitted", user, "Revision requested with proceeding", reason)
    await db.commit()
    return await _row(db, await _load(db, rev.id), user)


@router.get("")
async def list_revisions(
    scope: Literal["actionable", "all"] = "all", module: Optional[str] = None,
    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user),
):
    q = select(RevisionRequest).options(selectinload(RevisionRequest.proceedings)).order_by(RevisionRequest.created_at.desc())
    if module:
        q = q.where(RevisionRequest.module == module)
    if user.active_role == UserRole.STUDENT:
        q = q.where(RevisionRequest.student_id == user.id)
    out = []
    for rev in (await db.execute(q.limit(1000))).scalars().all():
        if scope == "actionable" and not await _my_step(db, rev, user):
            continue
        if scope == "all" and not await _can_view(db, rev, user):
            continue
        out.append(await _row(db, rev, user))
    return out


@router.get("/{rev_id}")
async def get_revision(rev_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    rev = await _load(db, rev_id)
    if not await _can_view(db, rev, user):
        raise HTTPException(404, "Revision not found.")
    return await _row(db, rev, user)


@router.get("/{rev_id}/proceedings/{proc_id}")
async def download_proceeding(rev_id: UUID, proc_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    rev = await _load(db, rev_id)
    proc = next((p for p in rev.proceedings if p.id == proc_id), None)
    if not proc or not await _can_view(db, rev, user):
        raise HTTPException(404, "Proceeding not found.")
    path = _dir(rev.id) / proc.stored_filename
    if not path.is_file():
        raise HTTPException(404, "The stored file is missing on the server.")
    return Response(path.read_bytes(), media_type="application/pdf",
                    headers={"Content-Disposition": f"inline; filename*=UTF-8''{urllib.parse.quote(proc.original_filename, safe='')}"})


async def _on_proceeding_approved(db: AsyncSession, rev: RevisionRequest) -> None:
    """Incharge approved the proceeding: open the target for changes (keeping the approved version for Super Admin)."""
    if rev.module == "synopsis":
        old = await db.get(Synopsis, rev.target_id)
        new = Synopsis(student_id=old.student_id, synopsis_type="revise", parent_synopsis_id=old.id, status="draft",
                       declaration_accepted=old.declaration_accepted, **{f: getattr(old, f) for f in _SYNOPSIS_COPY})
        db.add(new)
        await db.flush()
        rev.new_target_id = new.id
    elif rev.module == "ppw":
        from app.api.v1.endpoints.ppw import _PPW_LOAD_OPTIONS, _ppw_dict
        p = (await db.execute(select(Ppw).options(*_PPW_LOAD_OPTIONS).where(Ppw.id == rev.target_id))).scalar_one()
        rev.snapshot = jsonable(_ppw_dict(p))
        p.status = "draft"          # the student edits it again, then submits through the original chain
    else:
        members = (await db.execute(select(CommitteeMember).options(selectinload(CommitteeMember.faculty))
                                    .where(CommitteeMember.committee_id == rev.target_id))).scalars().all()
        rev.snapshot = {"members": [{"role": m.role, "faculty": m.faculty.full_name if m.faculty else None,
                                     "external_name": m.external_name, "external_institute": m.external_institute} for m in members]}
    rev.status = "editing"


def jsonable(value):
    """Make a serializer's output JSON-safe for the snapshot column (UUIDs, dates -> strings)."""
    import json
    return json.loads(json.dumps(value, default=str))


@router.post("/{rev_id}/approve")
async def approve_step(rev_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    rev = await _load(db, rev_id)
    if not await _my_step(db, rev, user):
        raise HTTPException(403, "You have no pending action on this revision.")
    now, step = datetime.now(timezone.utc), rev.status
    prefix = _PREFIX[step]
    setattr(rev, f"{prefix}_approved_by", user.id)
    setattr(rev, f"{prefix}_approved_at", now)
    log_event(db, "revision", rev.id, "approved", user, rv.STEP_LABEL[step])
    nxt = rv.next_step(step, rev.initiator_role)
    if nxt:
        rev.status = nxt
    else:
        await _on_proceeding_approved(db, rev)
    await db.commit()
    return await _row(db, await _load(db, rev.id), user)


@router.post("/{rev_id}/revert")
async def revert_step(rev_id: UUID, body: RevertIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    remark = body.remark.strip()
    if not remark:
        raise HTTPException(400, "A remark is required when reverting.")
    rev = await _load(db, rev_id)
    if not await _my_step(db, rev, user):
        raise HTTPException(403, "You have no pending action on this revision.")
    log_event(db, "revision", rev.id, "reverted", user, rv.STEP_LABEL[rev.status], remark)
    rev.status, rev.reverted_by, rev.reverted_at, rev.revert_remark = "reverted", user.id, datetime.now(timezone.utc), remark
    await db.commit()
    return await _row(db, await _load(db, rev.id), user)


@router.post("/{rev_id}/reupload")
async def reupload_proceeding(rev_id: UUID, file: UploadFile = File(...), db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """After a revert the starter uploads a corrected proceeding; the proceeding approval restarts from its first step."""
    rev = await _load(db, rev_id)
    if rev.status != "reverted" or user.id != rev.initiated_by:
        raise HTTPException(400, "Only the person who requested this revision can upload a new proceeding after a revert.")
    await _store_proceeding(db, rev, file, user)
    for prefix in ("ma", "hod", "incharge"):
        setattr(rev, f"{prefix}_approved_by", None)
        setattr(rev, f"{prefix}_approved_at", None)
    rev.status = rv.first_step(rev.initiator_role)
    log_event(db, "revision", rev.id, "resubmitted", user, "Corrected proceeding uploaded")
    await db.commit()
    return await _row(db, await _load(db, rev.id), user)


@router.post("/{rev_id}/cancel")
async def cancel_revision(rev_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.STUDENT, UserRole.FACULTY, UserRole.HOD))):
    """The starter may withdraw the request while the proceeding is still being approved or was returned."""
    rev = await _load(db, rev_id)
    if user.id != rev.initiated_by or rev.status not in ("ma_pending", "hod_pending", "incharge_pending", "reverted"):
        raise HTTPException(400, "This revision can no longer be cancelled.")
    rev.status = "cancelled"
    log_event(db, "revision", rev.id, "cancelled", user, "Cancelled by requester")
    await db.commit()
    return {"message": "Revision request cancelled."}
