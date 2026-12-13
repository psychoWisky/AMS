"""UG batch review: after the CoE compiles a professional-year batch, the Incharge Academic Cell (UG) decides whether it goes to the Moderation Committee.

    CoE compiles -> CoE forwards the batch -> Incharge: SEND TO MODERATION (committee flow, then the CoE recompiles and publishes)
                                                       or RETURN TO THE CoE (no moderation; the CoE publishes)
    Later, before anything is published, the Incharge may REQUEST the CoE to take a returned batch back; the CoE accepts (it returns to the Incharge, who may now send it
    to moderation) or rejects (it stays with the CoE).

A batch = (academic year, UG programme, professional year). State lives in `ams_ug_batch_reviews` (no row = still with the CoE); every action is audited (entity `ug_batch_review`)
and the history shown to the people in the chain is built from that audit trail plus the compile / moderation / publication records, so nothing is stored twice."""
from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.ug_moderation import _COE, _UG_INCHARGE, _active_members, _dean_covers, _deans, _program, _staff_in_scope
from app.core import ug
from app.core.dependencies import get_current_user, require_roles
from app.db.base import get_db
from app.models.academic import AcademicCalendar
from app.models.audit import AuditLog
from app.models.course import CourseOffering, OfferingFaculty
from app.models.grading import GradeEntry, GradeSheet
from app.models.ug import YEAR_LABELS, UgBatchReview, UgModerationCommittee, UgModerationMember, UgModerationProposal, UgYearResult
from app.models.user import DEAN_ROLES, College, CollegeProgram, Program, User, UserRole, UserRoleAssignment

router = APIRouter(prefix="/ug/batch-review", tags=["UG Batch Review"])

_ENTITY = "ug_batch_review"
_INCHARGE_BY_FACULTY = {"Veterinary": UserRole.INCHARGE_ACADEMIC_CELL_UG_VETERINARY, "Fishery": UserRole.INCHARGE_ACADEMIC_CELL_UG_FISHERY}
_ACTIONS = {
    "ug.batch.forward": "Forwarded to the Incharge Academic Cell (UG)",
    "ug.batch.send_to_moderation": "Sent to the Moderation Committee",
    "ug.batch.return_to_coe": "Returned to the Controller of Examination (no moderation)",
    "ug.batch.recall_request": "Asked the CoE to send the batch back",
    "ug.batch.recall_accept": "Accepted - batch returned to the Incharge Academic Cell",
    "ug.batch.recall_reject": "Rejected the request - batch stays with the CoE",
    "ug.moderation.committee_create": "Moderation committee formed",
    "ug.moderation.member_appoint": "Moderation committee member appointed",
    "ug.moderation.member_replace": "Moderation committee member replaced",
    "ug.moderation.propose": "Professor 1 proposed moderation",
    "ug.moderation.review_approve": "Professor 2 approved the proposal",
    "ug.moderation.review_reject": "Professor 2 rejected the proposal",
    "ug.moderation.dean_approve": "Dean approved the moderation",
    "ug.moderation.dean_reject": "Dean rejected the proposal",
    "ug.moderation.withdraw": "Proposal withdrawn",
}
_ROLE_LABEL = {"controller_of_examination": "Controller of Examination", "incharge_academic_cell_ug_veterinary": "Incharge Academic Cell (UG)",
               "incharge_academic_cell_ug_fishery": "Incharge Academic Cell (UG)", "dean_veterinary": "Dean Veterinary", "dean_fishery": "Dean Fishery", "associate_dean": "Associate Dean", "faculty": "Faculty", "hod": "HOD", "super_admin": "Super Admin"}


class BatchIn(BaseModel):
    calendar_id: UUID
    program_id: UUID
    professional_year: int
    college_id: UUID          # a batch is one college's students of a programme and professional year
    remark: Optional[str] = None


class DecideIn(BatchIn):
    decision: str      # "moderation" | "return"


class RecallDecisionIn(BatchIn):
    accept: bool


def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt else None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _clean(remark: Optional[str]) -> Optional[str]:
    return (remark or "").strip() or None


async def _incharge_ids(db: AsyncSession, program: Program) -> list:
    role = _INCHARGE_BY_FACULTY.get(program.faculty)
    if role is None:
        return []
    return list((await db.execute(select(UserRoleAssignment.user_id).join(User, User.id == UserRoleAssignment.user_id).where(
        UserRoleAssignment.role == role, User.is_active == True))).scalars().all())   # noqa: E712


async def _coe_ids(db: AsyncSession) -> list:
    return list((await db.execute(select(UserRoleAssignment.user_id).join(User, User.id == UserRoleAssignment.user_id).where(
        UserRoleAssignment.role == _COE, User.is_active == True))).scalars().all())   # noqa: E712


def _notify(db: AsyncSession, ids, title: str, message: str, review_id) -> None:
    for uid in {i for i in ids if i}:
        ug.notify(db, uid, title, message, _ENTITY, review_id)


async def _can_read(db: AsyncSession, user: User, program: Program, cal_id: UUID, year: int, college_id: UUID) -> bool:
    """Super Admin, CoE, the Dean of the batch's college, the UG Incharge of the programme; a committee member of the batch; a teacher of one of its offerings; the HOD of an offering's department."""
    if user.active_role in DEAN_ROLES:
        return _dean_covers(user, college_id)
    if _staff_in_scope(user, program):
        return True
    batch = (CourseOffering.calendar_id == cal_id, CourseOffering.ug_program_id == program.id, CourseOffering.professional_year == year)
    if user.active_role == UserRole.FACULTY:
        if (await db.execute(select(OfferingFaculty.id).join(CourseOffering, CourseOffering.id == OfferingFaculty.offering_id).where(*batch, OfferingFaculty.faculty_id == user.id).limit(1))).first():
            return True
        return bool((await db.execute(select(UgModerationMember.id).join(UgModerationCommittee, UgModerationCommittee.id == UgModerationMember.committee_id).where(
            UgModerationCommittee.calendar_id == cal_id, UgModerationCommittee.program_id == program.id, UgModerationCommittee.professional_year == year,
            UgModerationCommittee.college_id == college_id, UgModerationMember.faculty_id == user.id, UgModerationMember.removed_at.is_(None)).limit(1))).first())
    if user.active_role == UserRole.HOD and user.active_department_id:
        return bool((await db.execute(select(CourseOffering.id).where(*batch, CourseOffering.department_id == user.active_department_id).limit(1))).first())
    return False


async def _load_batch(db: AsyncSession, user: User, cal_id: UUID, program_id: UUID, year: int, college_id: UUID) -> Program:
    program = await _program(db, program_id)
    if (year not in (1, 2, 3, 4) or not await db.get(AcademicCalendar, cal_id)
            or not (await db.execute(select(CollegeProgram.id).where(CollegeProgram.college_id == college_id, CollegeProgram.program_id == program_id))).first()
            or not await _can_read(db, user, program, cal_id, year, college_id)):
        raise HTTPException(404, "UG batch not found.")
    return program


async def _review(db: AsyncSession, cal_id: UUID, program_id: UUID, year: int, college_id: UUID, *, lock: bool = False) -> Optional[UgBatchReview]:
    q = select(UgBatchReview).where(UgBatchReview.calendar_id == cal_id, UgBatchReview.program_id == program_id, UgBatchReview.professional_year == year,
                                    UgBatchReview.college_id == college_id)
    return (await db.execute(q.with_for_update() if lock else q)).scalar_one_or_none()


async def _counts(db: AsyncSession, cal_id: UUID, program_id: UUID, year: int, college_id: UUID) -> dict:
    batch = ug.batch_results(cal_id, program_id, year, college_id)
    row = (await db.execute(select(func.count(), func.count().filter(UgYearResult.status == "published"), func.max(UgYearResult.compiled_at), func.max(UgYearResult.published_at)).where(*batch))).one()
    return {"compiled": row[0], "published": row[1], "last_compiled_at": row[2], "last_published_at": row[3]}


async def _committee(db: AsyncSession, cal_id: UUID, program_id: UUID, year: int, college_id: UUID) -> Optional[UgModerationCommittee]:
    return (await db.execute(select(UgModerationCommittee).where(UgModerationCommittee.calendar_id == cal_id, UgModerationCommittee.program_id == program_id,
                                                                 UgModerationCommittee.professional_year == year, UgModerationCommittee.college_id == college_id))).scalar_one_or_none()


async def _holder(db: AsyncSession, review: Optional[UgBatchReview], committee: Optional[UgModerationCommittee], counts: dict) -> tuple:
    """-> (code, who currently has the batch, what is expected of them)"""
    if counts["compiled"] and counts["published"] == counts["compiled"]:
        return "published", "Published", "All compiled results of this batch are published."
    state = review.state if review else None
    if state is None:
        return "coe", "Controller of Examination", "Compile the batch, then forward it to the Incharge Academic Cell (UG)." if not counts["compiled"] else "Forward the compiled batch to the Incharge Academic Cell (UG)."
    if state == "with_incharge":
        return "incharge", "Incharge Academic Cell (UG)", "Decide: send to the Moderation Committee, or return it to the CoE without moderation."
    if state == "cleared":
        return "coe", "Controller of Examination", "No moderation: publish the results."
    if state == "recall_requested":
        return "coe", "Controller of Examination", "The Incharge asked for the batch back: accept or reject the request."
    if committee is None:
        return "incharge", "Incharge Academic Cell (UG)", "Form the Moderation Committee (Dean chairs; appoint Professors 1 and 2)."
    if committee.status == "moderated":
        return "coe", "Controller of Examination", "Moderation approved: recompile the results and publish."
    members = await _active_members(db, committee.id)
    if len(members) != 2:
        return "incharge", "Incharge Academic Cell (UG)", "Appoint both Professors of the Moderation Committee."
    pending = (await db.execute(select(UgModerationProposal.status).where(UgModerationProposal.committee_id == committee.id, UgModerationProposal.status.in_(("pending_review", "pending_dean"))))).scalar_one_or_none()
    if pending == "pending_review":
        return "professor2", "Moderation Committee - Professor 2", "Review the proposal."
    if pending == "pending_dean":
        return "dean", "Dean", "Give final approval to the moderation proposal."
    return "professor1", "Moderation Committee - Professor 1", "Propose grace (or moderation with zero grace)."


async def _events(db: AsyncSession, review: Optional[UgBatchReview], committee: Optional[UgModerationCommittee], counts: dict, cal_id: UUID, program_id: UUID, year: int, college_id: UUID) -> list:
    ents = []
    if review:
        ents.append((_ENTITY, [str(review.id)]))
    if committee:
        pids = [str(i) for i in (await db.execute(select(UgModerationProposal.id).where(UgModerationProposal.committee_id == committee.id))).scalars().all()]
        ents += [("ug_moderation_committee", [str(committee.id)]), ("ug_moderation_proposal", pids)]
    out = []
    for etype, ids in ents:
        if not ids:
            continue
        rows = (await db.execute(select(AuditLog, User).outerjoin(User, User.id == AuditLog.user_id).where(AuditLog.entity_type == etype, AuditLog.entity_id.in_(ids)))).all()
        for a, u in rows:
            if a.action not in _ACTIONS:
                continue
            remark = (a.new_value or {}).get("remark") if isinstance(a.new_value, dict) else None
            out.append({"at": _iso(a.created_at), "action": _ACTIONS[a.action], "by": u.full_name if u else None, "role": _ROLE_LABEL.get(a.role_context or "", a.role_context), "remark": remark})
    batch = ug.batch_results(cal_id, program_id, year, college_id)
    comp = (await db.execute(select(User, func.count(), func.max(UgYearResult.compiled_at)).join(User, User.id == UgYearResult.compiled_by).where(*batch).group_by(User.id))).all()
    for u, n, at in comp:
        out.append({"at": _iso(at), "action": f"Compiled {n} result(s) (latest compile shown)", "by": u.full_name, "role": _ROLE_LABEL["controller_of_examination"], "remark": None})
    pub = (await db.execute(select(User, func.count(), func.max(UgYearResult.published_at)).join(User, User.id == UgYearResult.published_by).where(*batch, UgYearResult.status == "published").group_by(User.id))).all()
    for u, n, at in pub:
        out.append({"at": _iso(at), "action": f"Published {n} result(s) (latest publication shown)", "by": u.full_name, "role": _ROLE_LABEL["controller_of_examination"], "remark": None})
    return sorted(out, key=lambda e: e["at"] or "")


async def _detail(db: AsyncSession, user: User, program: Program, cal_id: UUID, year: int, college_id: UUID) -> dict:
    review, committee, counts = (await _review(db, cal_id, program.id, year, college_id), await _committee(db, cal_id, program.id, year, college_id),
                                 await _counts(db, cal_id, program.id, year, college_id))
    college = await db.get(College, college_id)
    code, holder, expected = await _holder(db, review, committee, counts)
    state = review.state if review else None
    is_incharge = user.active_role in _UG_INCHARGE and _staff_in_scope(user, program)
    unpublished = counts["published"] == 0
    cal = await db.get(AcademicCalendar, cal_id)
    return {"calendar_id": str(cal_id), "academic_year": cal.academic_year if cal else None, "program_id": str(program.id), "program": program.name,
            "college_id": str(college_id), "college": college.name if college else None, "professional_year": year,
            "professional_year_label": YEAR_LABELS[year], "state": state, "holder_code": code, "holder": holder, "expected": expected,
            "compiled": counts["compiled"], "published": counts["published"], "committee_id": str(committee.id) if committee else None,
            "can": {"forward": user.active_role == _COE and state is None and counts["compiled"] > counts["published"],
                    "decide": is_incharge and state == "with_incharge",
                    "request_recall": is_incharge and state == "cleared" and unpublished,
                    "decide_recall": user.active_role == _COE and state == "recall_requested"},
            "history": await _events(db, review, committee, counts, cal_id, program.id, year, college_id)}


@router.get("")
async def batch_detail(calendar_id: UUID, program_id: UUID, professional_year: int, college_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    program = await _load_batch(db, user, calendar_id, program_id, professional_year, college_id)
    return await _detail(db, user, program, calendar_id, professional_year, college_id)


@router.get("/by-batch")
async def batches_of_year(calendar_id: UUID, program_id: UUID, professional_year: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """The batches (one per college) of a programme's professional year: the colleges of the students enrolled in its offerings or holding a compiled result."""
    from app.models.enrollment import StudentEnrollment
    enrolled = (select(User.college_id).join(StudentEnrollment, StudentEnrollment.student_id == User.id).join(CourseOffering, CourseOffering.id == StudentEnrollment.offering_id)
                .where(CourseOffering.calendar_id == calendar_id, CourseOffering.ug_program_id == program_id, CourseOffering.professional_year == professional_year, User.college_id.isnot(None)))
    resulted = (select(User.college_id).join(UgYearResult, UgYearResult.student_id == User.id)
                .where(UgYearResult.calendar_id == calendar_id, UgYearResult.program_id == program_id, UgYearResult.professional_year == professional_year, User.college_id.isnot(None)))
    out = []
    for cid in sorted({c for c in (await db.execute(enrolled.union(resulted))).scalars().all()}, key=str):
        try:
            program = await _load_batch(db, user, calendar_id, program_id, professional_year, cid)
        except HTTPException:
            continue
        out.append(await _detail(db, user, program, calendar_id, professional_year, cid))
    return sorted(out, key=lambda d: d["college"] or "")


@router.get("/by-sheet/{sheet_id}")
async def batch_of_sheet(sheet_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """The batches a UG gradesheet belongs to (for the gradesheet page): one per college of the students on the sheet - the result-stage progress after the gradesheet is finalised."""
    row = (await db.execute(select(CourseOffering).join(GradeSheet, GradeSheet.offering_id == CourseOffering.id).where(GradeSheet.id == sheet_id))).scalar_one_or_none()
    if row is None or row.professional_year is None or row.ug_program_id is None:
        raise HTTPException(404, "UG batch not found.")
    college_ids = list((await db.execute(select(User.college_id).join(GradeEntry, GradeEntry.student_id == User.id).where(GradeEntry.sheet_id == sheet_id, User.college_id.isnot(None))
                                         .distinct())).scalars().all())
    out = []
    for cid in college_ids:
        try:
            program = await _load_batch(db, user, row.calendar_id, row.ug_program_id, row.professional_year, cid)
        except HTTPException:
            continue            # a Dean sees only their own college's batch
        out.append(await _detail(db, user, program, row.calendar_id, row.professional_year, cid))
    if not out:
        raise HTTPException(404, "UG batch not found.")
    return sorted(out, key=lambda d: d["college"] or "")


@router.get("/list")
async def batch_list(db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.SUPER_ADMIN, _COE, *_UG_INCHARGE))):
    """Every batch with a compiled result that the caller may act on or watch (the CoE and Incharge inboxes)."""
    groups = (await db.execute(select(UgYearResult.calendar_id, UgYearResult.program_id, UgYearResult.professional_year, User.college_id)
                               .join(User, User.id == UgYearResult.student_id).where(User.college_id.isnot(None)).distinct())).all()
    out = []
    for cal_id, prog_id, year, college_id in groups:
        program = await db.get(Program, prog_id)
        if program is None or not _staff_in_scope(user, program):
            continue
        d = await _detail(db, user, program, cal_id, year, college_id)
        d.pop("history")
        out.append(d)
    return sorted(out, key=lambda d: (d["academic_year"] or "", d["program"], d["professional_year"], d["college"] or ""), reverse=False)


async def _locked_state(db: AsyncSession, body: BatchIn, user: User, roles: tuple) -> tuple:
    program = await _load_batch(db, user, body.calendar_id, body.program_id, body.professional_year, body.college_id)
    if user.active_role not in roles:
        raise HTTPException(403, "Insufficient permissions.")
    review = await _review(db, body.calendar_id, body.program_id, body.professional_year, body.college_id, lock=True)
    return program, review


def _audit(db, user, action, review, remark, **extra):
    ug.audit(db, user, action, _ENTITY, review.id, {"calendar_id": str(review.calendar_id), "program_id": str(review.program_id), "professional_year": review.professional_year,
                                                    "college_id": str(review.college_id),
                                                    "state": review.state, "remark": remark, **extra})


@router.post("/forward")
async def forward(body: BatchIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    program, review = await _locked_state(db, body, user, (_COE,))
    counts = await _counts(db, body.calendar_id, body.program_id, body.professional_year, body.college_id)
    if review is not None:
        raise HTTPException(409, "This batch has already been forwarded.")
    if not counts["compiled"]:
        raise HTTPException(409, "Compile the results of this batch before forwarding it.")
    if counts["published"] >= counts["compiled"]:
        raise HTTPException(409, "Every compiled result of this batch is already published.")
    review = UgBatchReview(calendar_id=body.calendar_id, program_id=body.program_id, professional_year=body.professional_year, college_id=body.college_id, state="with_incharge", updated_by=user.id)
    db.add(review)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "This batch has already been forwarded.")
    remark = _clean(body.remark)
    _audit(db, user, "ug.batch.forward", review, remark)
    _notify(db, await _incharge_ids(db, program), "UG batch awaiting your decision",
            f"{program.name} - {YEAR_LABELS[body.professional_year]}: the CoE compiled the results. Send the batch to moderation or return it to the CoE.", review.id)
    await db.commit()
    return {"state": review.state}


@router.post("/decide")
async def decide(body: DecideIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_UG_INCHARGE))):
    program, review = await _locked_state(db, body, user, _UG_INCHARGE)
    if not _staff_in_scope(user, program):
        raise HTTPException(404, "UG batch not found.")
    if body.decision not in ("moderation", "return"):
        raise HTTPException(422, "Decision must be 'moderation' or 'return'.")
    if review is None or review.state != "with_incharge":
        raise HTTPException(409, "This batch is not awaiting your decision.")
    counts = await _counts(db, body.calendar_id, body.program_id, body.professional_year, body.college_id)
    if counts["published"] >= counts["compiled"]:
        raise HTTPException(409, "Every compiled result of this batch is already published.")
    remark = _clean(body.remark)
    review.state, review.updated_by = ("in_moderation" if body.decision == "moderation" else "cleared"), user.id
    label = YEAR_LABELS[body.professional_year]
    if body.decision == "moderation":
        _audit(db, user, "ug.batch.send_to_moderation", review, remark)
        committee = await _committee(db, body.calendar_id, body.program_id, body.professional_year, body.college_id)
        who = [d.id for d in await _deans(db, body.college_id)] + ([m.faculty_id for m in (await _active_members(db, committee.id)).values()] if committee else [])
        _notify(db, who, "UG batch sent to moderation", f"{program.name} - {label} was sent to the Moderation Committee.", review.id)
        _notify(db, await _coe_ids(db), "UG batch sent to moderation", f"{program.name} - {label}: the Incharge sent the batch to moderation; publishing waits for the Dean's approval.", review.id)
    else:
        _audit(db, user, "ug.batch.return_to_coe", review, remark)
        _notify(db, await _coe_ids(db), "UG batch returned without moderation", f"{program.name} - {label}: no moderation is needed. You can publish the results.", review.id)
    await db.commit()
    return {"state": review.state}


@router.post("/recall-request")
async def recall_request(body: BatchIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_UG_INCHARGE))):
    program, review = await _locked_state(db, body, user, _UG_INCHARGE)
    if not _staff_in_scope(user, program):
        raise HTTPException(404, "UG batch not found.")
    if review is None or review.state != "cleared":
        raise HTTPException(409, "Only a batch returned to the CoE without moderation can be recalled.")
    if (await _counts(db, body.calendar_id, body.program_id, body.professional_year, body.college_id))["published"]:
        raise HTTPException(409, "Results of this batch are already published; moderation can no longer be added.")
    remark = _clean(body.remark)
    if not remark:
        raise HTTPException(422, "Give the reason for asking the CoE to send the batch back.")
    review.state, review.updated_by = "recall_requested", user.id
    _audit(db, user, "ug.batch.recall_request", review, remark)
    _notify(db, await _coe_ids(db), "Request to send a UG batch back", f"{program.name} - {YEAR_LABELS[body.professional_year]}: the Incharge asks you to send the batch back for moderation. Accept or reject.", review.id)
    await db.commit()
    return {"state": review.state}


@router.post("/recall-decision")
async def recall_decision(body: RecallDecisionIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(_COE))):
    program, review = await _locked_state(db, body, user, (_COE,))
    if review is None or review.state != "recall_requested":
        raise HTTPException(409, "There is no request to decide on for this batch.")
    if (await _counts(db, body.calendar_id, body.program_id, body.professional_year, body.college_id))["published"]:
        raise HTTPException(409, "Results of this batch are already published.")
    remark = _clean(body.remark)
    if not body.accept and not remark:
        raise HTTPException(422, "A remark is required to reject the request.")
    review.state, review.updated_by = ("with_incharge" if body.accept else "cleared"), user.id
    _audit(db, user, "ug.batch.recall_accept" if body.accept else "ug.batch.recall_reject", review, remark)
    _notify(db, await _incharge_ids(db, program), "Your request about a UG batch was " + ("accepted" if body.accept else "rejected"),
            f"{program.name} - {YEAR_LABELS[body.professional_year]}: " + ("the batch is back with you; you can now send it to moderation." if body.accept else f"the CoE rejected the request. {remark}"), review.id)
    await db.commit()
    return {"state": review.state}
