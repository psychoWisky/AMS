"""UG Moderation Committee (docs/UG_MODERATION_COLLEGE_INTERNSHIP_IMPLEMENTATION_PLAN.md). MANDATORY before a professional-year result is published:

    CoE compiles the batch -> committee (UG Dean + two faculty chosen by the Incharge Academic Cell UG) -> Professor 1 proposes -> Professor 2 approves -> Dean approves
    -> the batch returns to the CoE, who recompiles and publishes (`/ug/results/coe/publish` refuses until then).

A batch = (academic year, UG programme, professional year). Grace goes to ONE credit course and ONE component (Theory = converted /60 or Practical = converted /40),
never both; cumulative limit per batch = the committee's `grace_limit` (setting UG_MODERATION_GRACE_LIMIT, default 3, snapshotted); up to 2 decimals; zero grace is
allowed with a remark. Grace reaches results only through `app.core.ug.load_attempts` at compilation; original marks are never modified. Every action is audited and
authorised server-side by role AND relationship (committee seat, Dean); a record out of scope is 404."""
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import ug, ug_calc
from app.core.config import settings
from app.core.dependencies import get_current_user, require_roles
from app.core.student_scope import incharge_can_access_program, incharge_scopes_held
from app.db.base import get_db
from app.models.academic import AcademicCalendar
from app.models.course import Course, CourseOffering
from app.models.grading import GradeSheet
from app.models.ug import (IN_FLIGHT, YEAR_LABELS, UgBatchReview, UgModerationCommittee, UgModerationMember, UgModerationProposal, UgYearResult)
from app.models.user import DEAN_ROLES, College, CollegeProgram, Program, User, UserRole, UserRoleAssignment

router = APIRouter(prefix="/ug/moderation", tags=["UG Moderation"])

_COE = UserRole.CONTROLLER_OF_EXAMINATION
_UG_INCHARGE = (UserRole.INCHARGE_ACADEMIC_CELL_UG_VETERINARY, UserRole.INCHARGE_ACADEMIC_CELL_UG_FISHERY)
_SETUP_ROLES = (UserRole.SUPER_ADMIN, _COE, *_UG_INCHARGE)
_MEMBER_ROLES = (UserRole.FACULTY, UserRole.HOD)          # a member acts under a teaching role


def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt else None


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _program(db: AsyncSession, program_id: UUID) -> Program:
    p = await db.get(Program, program_id)
    if not p or p.level != "UG":
        raise HTTPException(404, "UG programme not found.")
    return p


def _staff_in_scope(user: User, program: Program) -> bool:
    if user.active_role in (UserRole.SUPER_ADMIN, _COE, *DEAN_ROLES):
        return True
    return user.active_role in _UG_INCHARGE and incharge_can_access_program(incharge_scopes_held(user), program)


async def _active_members(db: AsyncSession, committee_id: UUID) -> dict:
    rows = (await db.execute(select(UgModerationMember).where(UgModerationMember.committee_id == committee_id, UgModerationMember.removed_at.is_(None)))).scalars().all()
    return {m.seat: m for m in rows}


async def _my_seat(db: AsyncSession, c: UgModerationCommittee, user: User) -> Optional[int]:
    if user.active_role not in _MEMBER_ROLES:
        return None
    return next((s for s, m in (await _active_members(db, c.id)).items() if m.faculty_id == user.id), None)


async def _load(db: AsyncSession, committee_id: UUID, user: User, *, lock: bool = False) -> tuple:
    q = select(UgModerationCommittee).where(UgModerationCommittee.id == committee_id)
    c = (await db.execute(q.with_for_update() if lock else q)).scalar_one_or_none()
    if not c:
        raise HTTPException(404, "Moderation committee not found.")
    program = await db.get(Program, c.program_id)
    if user.active_role in DEAN_ROLES and not _dean_covers(user, c.college_id):      # a Dean sees only their own college's batches
        raise HTTPException(404, "Moderation committee not found.")
    if not (_staff_in_scope(user, program) or await _my_seat(db, c, user)):
        raise HTTPException(404, "Moderation committee not found.")
    return c, program


def _batch(c) -> tuple:
    return (CourseOffering.calendar_id == c.calendar_id, CourseOffering.ug_program_id == c.program_id, CourseOffering.professional_year == c.professional_year)


_LEGACY_NO_GRACE = ("Some results of this batch were published before moderation became mandatory; grace would change results that are already published, so this "
                    "batch can be moderated with zero grace only.")


async def _batch_counts(db: AsyncSession, c) -> dict:
    """compiled / published counts plus the transition state (docs/UG_EXPANSION_IMPLEMENTATION_STATUS.md §6):
    `legacy` = results published BEFORE this batch's Dean-approved moderation - possible only for publications made before moderation became mandatory, because the
    publication gate admits no other; `frozen` = a result was published AFTER the Dean's approval, so the moderation can no longer change. Legacy publications alone
    never freeze the committee (otherwise a partly published pre-rollout batch could never be moderated and its remaining students could never be published)."""
    batch = ug.batch_results(c.calendar_id, c.program_id, c.professional_year, c.college_id)
    base = select(func.count()).select_from(UgYearResult).where(*batch)
    pubs = await ug.result_publications(db, *batch)
    moderated_at = c.moderated_at if c.status == "moderated" else None
    return {"compiled": (await db.execute(base)).scalar_one(), "published": (await db.execute(base.where(UgYearResult.status == "published"))).scalar_one(),
            "legacy": len({rid for rid, at in pubs if moderated_at is None or at < moderated_at}),
            "frozen": moderated_at is not None and any(at >= moderated_at for _, at in pubs)}


async def _deans(db: AsyncSession, college_id: UUID) -> list[User]:
    """The Dean (Dean Veterinary / Dean Fishery / Associate Dean) of the college: moderation is per college, each college's Dean approves their own students' batch."""
    return list((await db.execute(select(User).join(UserRoleAssignment, UserRoleAssignment.user_id == User.id)
                                  .where(UserRoleAssignment.role.in_(DEAN_ROLES), UserRoleAssignment.college_id == college_id, User.is_active == True)   # noqa: E712
                                  .order_by(UserRoleAssignment.assigned_at))).scalars().unique().all())


def _dean_covers(user: User, college_id: UUID) -> bool:
    """The signed-in user is the Dean of this college."""
    a = getattr(user, "active_role_assignment", None)
    return bool(user.active_role in DEAN_ROLES and a is not None and a.college_id == college_id)


def _notify_many(db, ids, title, message, cid) -> None:
    for uid in {i for i in ids if i}:
        ug.notify(db, uid, title, message, "ug_moderation_committee", cid)


async def _coe_ids(db: AsyncSession) -> list:
    return list((await db.execute(select(UserRoleAssignment.user_id).where(UserRoleAssignment.role == _COE))).scalars().all())


# ── Committees ───────────────────────────────────────────────────────────────

class CommitteeIn(BaseModel):
    calendar_id: UUID
    program_id: UUID
    professional_year: int
    college_id: UUID          # moderation is per college: each college's Dean approves their own students


@router.get("/committees")
async def list_committees(calendar_id: Optional[UUID] = None, program_id: Optional[UUID] = None, professional_year: Optional[int] = None,
                          db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Staff in scope (Super Admin, CoE, the Dean, the UG Incharge of the programme) see every committee; a faculty member sees only the committees they sit on."""
    q = select(UgModerationCommittee, Program, AcademicCalendar).join(Program, Program.id == UgModerationCommittee.program_id).join(
        AcademicCalendar, AcademicCalendar.id == UgModerationCommittee.calendar_id).order_by(AcademicCalendar.academic_year.desc(), Program.name, UgModerationCommittee.professional_year)
    if calendar_id:
        q = q.where(UgModerationCommittee.calendar_id == calendar_id)
    if program_id:
        q = q.where(UgModerationCommittee.program_id == program_id)
    if professional_year:
        q = q.where(UgModerationCommittee.professional_year == professional_year)
    if user.active_role in _MEMBER_ROLES:
        q = q.where(UgModerationCommittee.id.in_(select(UgModerationMember.committee_id).where(UgModerationMember.faculty_id == user.id, UgModerationMember.removed_at.is_(None))))
    elif user.active_role not in (*_SETUP_ROLES, *DEAN_ROLES):
        raise HTTPException(403, "Insufficient permissions.")
    colleges = {c.id: c.name for c in (await db.execute(select(College))).scalars().all()}
    out = []
    for c, p, cal in (await db.execute(q)).all():
        if user.active_role in _UG_INCHARGE and not _staff_in_scope(user, p):
            continue
        if user.active_role in DEAN_ROLES and not _dean_covers(user, c.college_id):
            continue
        pending = (await db.execute(select(UgModerationProposal.status).where(UgModerationProposal.committee_id == c.id, UgModerationProposal.status.in_(IN_FLIGHT)))).scalar_one_or_none()
        out.append({"id": str(c.id), "calendar_id": str(c.calendar_id), "academic_year": cal.academic_year, "program_id": str(p.id), "program": p.name,
                    "college_id": str(c.college_id), "college": colleges.get(c.college_id),
                    "professional_year": c.professional_year, "professional_year_label": YEAR_LABELS[c.professional_year], "status": c.status,
                    "grace_limit": str(c.grace_limit), "members": len(await _active_members(db, c.id)), "pending": pending, "moderated_at": _iso(c.moderated_at)})
    return out


@router.get("/transition")
async def transition_report(db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_SETUP_ROLES))):
    """READ-ONLY rollout report: every batch with a compiled UG result and what mandatory moderation now requires of it. Nothing is written.
    `awaiting_publication` = compiled, not yet published; `first_publication_pending` = of those, never published before (these need the Dean-approved moderation);
    `legacy_published` = published before moderation was approved for the batch (republication after a supplementary / make-up stays possible without moderation)."""
    groups = (await db.execute(select(UgYearResult.calendar_id, UgYearResult.program_id, UgYearResult.professional_year, User.college_id)
                               .join(User, User.id == UgYearResult.student_id).where(User.college_id.isnot(None)).distinct())).all()
    colleges = {c.id: c.name for c in (await db.execute(select(College))).scalars().all()}
    committees = {(c.calendar_id, c.program_id, c.professional_year, c.college_id): c for c in (await db.execute(select(UgModerationCommittee))).scalars().all()}
    programs = {p.id: p for p in (await db.execute(select(Program).where(Program.id.in_({g[1] for g in groups})))).scalars().all()} if groups else {}
    years = {c.id: c.academic_year for c in (await db.execute(select(AcademicCalendar).where(AcademicCalendar.id.in_({g[0] for g in groups})))).scalars().all()} if groups else {}
    out = []
    for cal_id, prog_id, year, college_id in groups:
        program = programs.get(prog_id)
        if program is None or not _staff_in_scope(user, program):
            continue
        c = committees.get((cal_id, prog_id, year, college_id))
        moderated_at = c.moderated_at if c is not None and c.status == "moderated" else None
        batch = ug.batch_results(cal_id, prog_id, year, college_id)
        pubs = await ug.result_publications(db, *batch)
        ever = {rid for rid, _ in pubs}
        legacy = {rid for rid, at in pubs if moderated_at is None or at < moderated_at}
        waiting = (await db.execute(select(UgYearResult.id, UgYearResult.compiled_at).where(*batch, UgYearResult.status != "published"))).all()
        first = [rid for rid, _ in waiting if rid not in ever]
        stale = [rid for rid, at in waiting if rid not in legacy and moderated_at is not None and (at is None or at < moderated_at)]
        if not waiting:
            action = "Nothing awaiting publication."
        elif first and moderated_at is None:
            action = ("Form / complete the moderation committee and obtain the Dean's approval (zero grace only: results were already published), then recompile and publish."
                      if legacy else "Form / complete the moderation committee and obtain the Dean's approval, then recompile and publish.")
        elif stale:
            action = "Moderation approved: recompile the results compiled before the approval, then publish."
        else:
            action = "Ready to publish."
        out.append({"calendar_id": str(cal_id), "academic_year": years.get(cal_id), "program_id": str(prog_id), "program": program.name, "college_id": str(college_id), "college": colleges.get(college_id), "professional_year": year,
                    "professional_year_label": YEAR_LABELS[year], "committee_id": str(c.id) if c else None, "committee_status": c.status if c else None,
                    "moderated_at": _iso(moderated_at), "awaiting_publication": len(waiting), "first_publication_pending": len(first),
                    "legacy_published": len(legacy), "grace_permitted": not legacy, "action": action})
    out.sort(key=lambda r: (r["academic_year"] or "", r["program"], r["professional_year"], r["college"] or ""))
    return out


@router.post("/committees", status_code=201)
async def create_committee(body: CommitteeIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.SUPER_ADMIN, *_UG_INCHARGE))):   # not the CoE
    """Create the committee of one batch (one per academic year x UG programme x professional year). The UG Dean chairs it; the grace limit is copied from the setting."""
    program = await _program(db, body.program_id)
    if not _staff_in_scope(user, program):
        raise HTTPException(404, "UG programme not found.")
    if body.professional_year not in (1, 2, 3, 4):
        raise HTTPException(422, "Professional year must be 1, 2, 3 or 4.")
    if not await db.get(AcademicCalendar, body.calendar_id):
        raise HTTPException(404, "Academic year not found.")
    has = (await db.execute(select(func.count()).select_from(CourseOffering).where(CourseOffering.calendar_id == body.calendar_id, CourseOffering.ug_program_id == body.program_id,
                                                                                  CourseOffering.professional_year == body.professional_year))).scalar_one()
    if not has:
        raise HTTPException(400, "This batch has no UG course offerings.")
    if not (await db.execute(select(CollegeProgram.id).where(CollegeProgram.college_id == body.college_id, CollegeProgram.program_id == body.program_id))).first():
        raise HTTPException(400, "This college does not offer the programme.")
    deans = await _deans(db, body.college_id)
    if not deans:
        raise HTTPException(409, "No Dean is assigned to this college. Assign the Dean (with the college) before forming a moderation committee.")
    dean = deans[0]
    c = UgModerationCommittee(calendar_id=body.calendar_id, program_id=body.program_id, professional_year=body.professional_year, college_id=body.college_id, dean_id=dean.id,
                              grace_limit=Decimal(str(settings.UG_MODERATION_GRACE_LIMIT)), created_by=user.id)
    db.add(c)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "This batch already has a moderation committee.")
    ug.audit(db, user, "ug.moderation.committee_create", "ug_moderation_committee", c.id, {"calendar_id": str(c.calendar_id), "program_id": str(c.program_id),
             "professional_year": c.professional_year, "college_id": str(c.college_id), "dean_id": str(dean.id), "grace_limit": str(c.grace_limit)})
    await db.commit()
    return {"id": str(c.id)}


@router.get("/eligible-faculty")
async def eligible_faculty(q: Optional[str] = None, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.SUPER_ADMIN, *_UG_INCHARGE))):
    """The faculty list the Incharge Academic Cell (UG) chooses committee members from: active users holding the Faculty role (the Dean is excluded)."""
    stmt = (select(User).join(UserRoleAssignment, UserRoleAssignment.user_id == User.id).options(selectinload(User.department))
            .where(UserRoleAssignment.role == UserRole.FACULTY, User.is_active == True).distinct().order_by(User.first_name, User.last_name).limit(500))  # noqa: E712
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where((User.first_name.ilike(like)) | (User.last_name.ilike(like)) | (User.email.ilike(like)))
    dean_ids = set((await db.execute(select(UserRoleAssignment.user_id).where(UserRoleAssignment.role.in_(DEAN_ROLES)))).scalars().all())
    return [{"id": str(u.id), "name": u.full_name, "email": u.email, "designation": u.designation, "department": u.department.name if u.department else None}
            for u in (await db.execute(stmt)).scalars().all() if u.id not in dean_ids]


class MemberIn(BaseModel):
    seat: int
    faculty_id: UUID
    reason: Optional[str] = None


@router.put("/committees/{committee_id}/members")
async def set_member(committee_id: UUID, body: MemberIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.SUPER_ADMIN, *_UG_INCHARGE))):
    """Appoint (or replace) Professor 1 (seat 1, proposes) or Professor 2 (seat 2, approves). A faculty member may sit on several committees, but never on both seats of
    one. A replaced member is end-dated with the reason (history kept); a proposal in flight is withdrawn and the members are notified."""
    c, _ = await _load(db, committee_id, user, lock=True)
    if body.seat not in (1, 2):
        raise HTTPException(422, "Seat must be 1 (Professor 1) or 2 (Professor 2).")
    if (await _batch_counts(db, c))["frozen"]:
        raise HTTPException(409, "Results of this batch are already published; the committee can no longer change.")
    fac = (await db.execute(select(User).join(UserRoleAssignment, UserRoleAssignment.user_id == User.id).where(
        User.id == body.faculty_id, UserRoleAssignment.role == UserRole.FACULTY, User.is_active == True))).scalars().first()   # noqa: E712
    if not fac:
        raise HTTPException(400, "Choose an active faculty member from the faculty list.")
    if c.dean_id == fac.id:
        raise HTTPException(400, "The Dean chairs the committee and cannot also be a member.")
    members = await _active_members(db, c.id)
    other = members.get(2 if body.seat == 1 else 1)
    if other and other.faculty_id == fac.id:
        raise HTTPException(409, "The same faculty member cannot hold both seats of one committee.")
    current = members.get(body.seat)
    if current and current.faculty_id == fac.id:
        return {"message": "No change."}
    withdrawn = None
    if current:
        if not (body.reason or "").strip():
            raise HTTPException(422, "A reason is required to replace a committee member.")
        current.removed_at, current.removed_by, current.removed_reason = _now(), user.id, body.reason.strip()
        p = (await db.execute(select(UgModerationProposal).where(UgModerationProposal.committee_id == c.id, UgModerationProposal.status.in_(IN_FLIGHT)))).scalar_one_or_none()
        if p:
            p.status, p.closed_by, p.closed_at = "withdrawn", user.id, _now()
            withdrawn = str(p.id)
        await db.flush()
    db.add(UgModerationMember(committee_id=c.id, faculty_id=fac.id, seat=body.seat, appointed_by=user.id))
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "This committee membership conflicts with a concurrent change. Refresh and try again.")
    ug.audit(db, user, "ug.moderation.member_" + ("replace" if current else "appoint"), "ug_moderation_committee", c.id,
             {"seat": body.seat, "faculty_id": str(fac.id), "reason": body.reason, "withdrawn_proposal": withdrawn},
             {"seat": body.seat, "faculty_id": str(current.faculty_id)} if current else None)
    _notify_many(db, [fac.id], "Moderation committee appointment", f"You are Professor {body.seat} of a UG moderation committee.", c.id)
    if withdrawn:
        _notify_many(db, [m.faculty_id for m in members.values()] + [c.dean_id], "Moderation proposal withdrawn", "A committee member was replaced; the pending proposal was withdrawn.", c.id)
    await db.commit()
    return {"message": "Member appointed.", "withdrawn_proposal": withdrawn}


async def _batch_offerings(db: AsyncSession, c, *, legacy: bool = False) -> list:
    """The courses of the batch with whether each may receive grace (a CREDIT, marks-based course with an approved original - New - UG gradesheet, in a batch with no
    result published before moderation became mandatory)."""
    offs = (await db.execute(select(CourseOffering, Course).join(Course, Course.id == CourseOffering.course_id).where(*_batch(c)).order_by(Course.course_number))).all()
    approved_new = set((await db.execute(select(GradeSheet.offering_id).where(GradeSheet.offering_id.in_([o.id for o, _ in offs]), GradeSheet.scheme == "ug",
                                                                           GradeSheet.gradesheet_type == "new", GradeSheet.status == "approved"))).scalars().all()) if offs else set()
    out = []
    for o, course in offs:
        non_credit = course.credit_type == "non_credit" or bool(course.is_ncc)
        why = ("non-credit (S / US) course" if non_credit else "results already published before moderation became mandatory" if legacy
               else None if o.id in approved_new else "no approved original gradesheet yet")
        out.append({"offering_id": str(o.id), "course_number": course.course_number, "course_title": course.title, "non_credit": non_credit, "ncc": bool(course.is_ncc),
                    "grace_allowed": why is None, "reason": why})
    return out


def _proposal_dict(p: UgModerationProposal, names: dict, courses: dict) -> dict:
    return {"id": str(p.id), "number": p.number, "status": p.status, "no_grace": p.no_grace, "offering_id": str(p.offering_id) if p.offering_id else None,
            "course_number": courses.get(p.offering_id), "component": p.component, "marks": str(p.marks), "remark": p.remark,
            "proposed_by": names.get(p.proposed_by), "proposed_at": _iso(p.proposed_at), "reviewed_by": names.get(p.reviewed_by), "reviewed_at": _iso(p.reviewed_at),
            "review_remark": p.review_remark, "dean_by": names.get(p.dean_by), "dean_at": _iso(p.dean_at), "dean_remark": p.dean_remark,
            "closed_at": _iso(p.closed_at), "supersedes_id": str(p.supersedes_id) if p.supersedes_id else None}


@router.get("/committees/{committee_id}")
async def committee_detail(committee_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    c, program = await _load(db, committee_id, user)
    cal = await db.get(AcademicCalendar, c.calendar_id)
    all_members = (await db.execute(select(UgModerationMember).where(UgModerationMember.committee_id == c.id).order_by(UgModerationMember.appointed_at))).scalars().all()
    proposals = (await db.execute(select(UgModerationProposal).where(UgModerationProposal.committee_id == c.id).order_by(UgModerationProposal.number))).scalars().all()
    ids = {m.faculty_id for m in all_members} | {c.dean_id} | {x for p in proposals for x in (p.proposed_by, p.reviewed_by, p.dean_by)}
    names = {u.id: u.full_name for u in (await db.execute(select(User).where(User.id.in_([i for i in ids if i])))).scalars().all()}
    counts = await _batch_counts(db, c)
    offerings = await _batch_offerings(db, c, legacy=bool(counts["legacy"]))
    courses = {UUID(o["offering_id"]): o["course_number"] for o in offerings}
    seat = await _my_seat(db, c, user)
    in_flight = next((p for p in proposals if p.status in IN_FLIGHT), None)
    approved = next((p for p in proposals if p.status == "approved"), None)
    complete = len([m for m in all_members if m.removed_at is None]) == 2
    return {
        "id": str(c.id), "academic_year": cal.academic_year if cal else None, "calendar_id": str(c.calendar_id), "program_id": str(program.id), "program": program.name,
        "college_id": str(c.college_id), "college": (await db.get(College, c.college_id)).name,
        "professional_year": c.professional_year, "professional_year_label": YEAR_LABELS[c.professional_year], "status": c.status, "moderated_at": _iso(c.moderated_at),
        "grace_limit": str(c.grace_limit), "dean": names.get(c.dean_id), "complete": complete, "results_compiled": counts["compiled"], "results_published": counts["published"],
        "legacy_published": counts["legacy"], "frozen": counts["frozen"], "grace_permitted": not counts["legacy"],
        "members": [{"id": str(m.id), "seat": m.seat, "faculty_id": str(m.faculty_id), "name": names.get(m.faculty_id), "appointed_at": _iso(m.appointed_at),
                     "removed_at": _iso(m.removed_at), "removed_reason": m.removed_reason, "active": m.removed_at is None} for m in all_members],
        "proposals": [_proposal_dict(p, names, courses) for p in proposals],
        "approved": _proposal_dict(approved, names, courses) if approved else None,
        "offerings": offerings, "my_seat": seat,
        "can_propose": bool(seat == 1 and complete and not in_flight and counts["compiled"] and not counts["frozen"]),
        "can_review": bool(seat == 2 and in_flight and in_flight.status == "pending_review" and in_flight.proposed_by != user.id),
        "can_dean": bool(_dean_covers(user, c.college_id) and in_flight and in_flight.status == "pending_dean" and not counts["frozen"]),
        "can_manage_members": bool(user.active_role in (UserRole.SUPER_ADMIN, *_UG_INCHARGE) and not counts["frozen"]),
    }


def _valid_marks(marks: Decimal, limit: Decimal) -> Decimal:
    if marks.as_tuple().exponent < -2:
        raise HTTPException(422, "Grace marks may have at most two decimal places.")
    if marks <= 0:
        raise HTTPException(422, "Grace marks must be greater than zero (use 'moderate with zero grace' for none).")
    if marks > limit:
        raise HTTPException(422, f"Grace marks cannot exceed the batch limit of {limit}.")
    return marks


async def _grace_target(db: AsyncSession, c, offering_id: UUID) -> tuple:
    o = await db.get(CourseOffering, offering_id)
    if not o or (o.calendar_id, o.ug_program_id, o.professional_year) != (c.calendar_id, c.program_id, c.professional_year):
        raise HTTPException(400, "Choose a course of this batch.")
    course = await db.get(Course, o.course_id)
    if course.credit_type == "non_credit" or course.is_ncc:
        raise HTTPException(400, "Grace is not permitted on a non-credit (S / US) course.")
    sheets = (await db.execute(select(GradeSheet).where(GradeSheet.offering_id == o.id, GradeSheet.scheme == "ug", GradeSheet.gradesheet_type == "new", GradeSheet.status == "approved")
                               .options(selectinload(GradeSheet.components), selectinload(GradeSheet.entries)))).scalars().all()
    if not sheets:
        raise HTTPException(400, "This course has no approved original (New) gradesheet; grace applies to the original examination only.")
    return o, course, sheets


@router.get("/committees/{committee_id}/preview")
async def preview(committee_id: UUID, offering_id: UUID, component: str, marks: Decimal, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """The effect of a grace proposal, computed from the ORIGINAL marks (nothing is stored): students affected, capped, and turned from F to pass."""
    c, _ = await _load(db, committee_id, user)
    if component not in ("theory", "practical"):
        raise HTTPException(422, "Component must be theory or practical.")
    marks = _valid_marks(marks, c.grace_limit)
    o, course, sheets = await _grace_target(db, c, offering_id)
    from app.models.grading import GradeEntry
    proposal = type("P", (), {"component": component, "marks": marks})()
    rows, stats = [], {"students": 0, "eligible": 0, "absent_or_excluded": 0, "capped": 0, "f_to_pass": 0}
    for sheet in sheets:
        entries = (await db.execute(select(GradeEntry).where(GradeEntry.sheet_id == sheet.id).options(selectinload(GradeEntry.marks), selectinload(GradeEntry.student)))).scalars().all()
        for e in entries:
            if e.student.college_id != c.college_id:        # grace of this committee applies to its own college's students only
                continue
            stats["students"] += 1
            before = ug.compute_entry(sheet, e)
            after = ug.graced_outcome(sheet, e, proposal)
            if after is None:
                stats["absent_or_excluded"] += 1
                rows.append({"student": e.student.full_name, "roll": e.student.student_roll, "before": before["status"], "after": before["status"], "applied": None, "excluded": True})
                continue
            applied = after["grace_theory_applied" if component == "theory" else "grace_practical_applied"] or Decimal(0)
            stats["eligible"] += 1
            stats["capped"] += int(applied < marks)
            stats["f_to_pass"] += int(before["status"] == "F" and after["status"] == "pass")
            key = "theory_60" if component == "theory" else "practical_40"
            rows.append({"student": e.student.full_name, "roll": e.student.student_roll, "before": before["status"], "after": after["status"], "excluded": False,
                         "component_before": ug_calc.display3(before[key]), "component_after": ug_calc.display3(after[key]), "applied": ug_calc.display2(applied)})
    return {"course_number": course.course_number, "component": component, "marks": str(marks), **stats, "rows": rows}


class ProposalIn(BaseModel):
    no_grace: bool = False
    offering_id: Optional[UUID] = None
    component: Optional[str] = None
    marks: Optional[Decimal] = None
    remark: Optional[str] = None


@router.post("/committees/{committee_id}/proposals", status_code=201)
async def propose(committee_id: UUID, body: ProposalIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Professor 1 proposes grace for ONE course and ONE component, or moderation with zero grace (remark mandatory). Allowed once the CoE has compiled the batch and
    before any of its results is published. The committee row is locked, so concurrent proposals are serialised; the database also allows one in flight."""
    c, _ = await _load(db, committee_id, user, lock=True)
    if await _my_seat(db, c, user) != 1:
        raise HTTPException(403, "Only Professor 1 of this committee proposes moderation.")
    if len(await _active_members(db, c.id)) != 2:
        raise HTTPException(409, "The committee is incomplete: both professors must be appointed.")
    counts = await _batch_counts(db, c)
    if not counts["compiled"]:
        raise HTTPException(409, "The Controller of Examination has not compiled this batch yet.")
    if (await db.execute(select(UgBatchReview.state).where(UgBatchReview.calendar_id == c.calendar_id, UgBatchReview.program_id == c.program_id,
                                                           UgBatchReview.professional_year == c.professional_year, UgBatchReview.college_id == c.college_id))).scalar_one_or_none() != "in_moderation":
        raise HTTPException(409, "The Incharge Academic Cell (UG) has not sent this batch to moderation.")
    if counts["frozen"]:
        raise HTTPException(409, "Results of this batch are already published; moderation can no longer change.")
    if (await db.execute(select(UgModerationProposal.id).where(UgModerationProposal.committee_id == c.id, UgModerationProposal.status.in_(IN_FLIGHT)))).first():
        raise HTTPException(409, "A proposal of this committee is already awaiting approval.")
    remark = (body.remark or "").strip() or None
    if body.no_grace:
        if body.offering_id or body.component or body.marks:
            raise HTTPException(422, "A zero-grace moderation names no course, component or marks.")
        if not remark:
            raise HTTPException(422, "A remark is required to moderate with zero grace.")
        offering_id, component, marks = None, None, Decimal(0)
    else:
        if not body.offering_id or body.component not in ("theory", "practical") or body.marks is None:
            raise HTTPException(422, "Choose ONE course, ONE component (theory or practical) and the grace marks.")
        if counts["legacy"]:
            raise HTTPException(409, _LEGACY_NO_GRACE)
        marks = _valid_marks(Decimal(str(body.marks)), c.grace_limit)
        await _grace_target(db, c, body.offering_id)
        offering_id, component = body.offering_id, body.component
    number = ((await db.execute(select(func.max(UgModerationProposal.number)).where(UgModerationProposal.committee_id == c.id))).scalar_one() or 0) + 1
    p = UgModerationProposal(committee_id=c.id, number=number, no_grace=body.no_grace, offering_id=offering_id, component=component, marks=marks, remark=remark,
                             status="pending_review", proposed_by=user.id)
    db.add(p)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "A proposal of this committee is already awaiting approval.")
    ug.audit(db, user, "ug.moderation.propose", "ug_moderation_proposal", p.id, {"committee_id": str(c.id), "number": number, "no_grace": body.no_grace,
             "offering_id": str(offering_id) if offering_id else None, "component": component, "marks": str(marks), "remark": remark})
    _notify_many(db, [m.faculty_id for s, m in (await _active_members(db, c.id)).items() if s == 2], "Moderation proposal awaiting your approval",
                 "Professor 1 has proposed moderation for a UG batch.", c.id)
    await db.commit()
    return {"id": str(p.id), "status": p.status}


class DecisionIn(BaseModel):
    approve: bool
    remark: Optional[str] = None


async def _load_proposal(db: AsyncSession, proposal_id: UUID, user: User) -> tuple:
    p = await db.get(UgModerationProposal, proposal_id)
    if not p:
        raise HTTPException(404, "Proposal not found.")
    c, program = await _load(db, p.committee_id, user, lock=True)
    p = (await db.execute(select(UgModerationProposal).where(UgModerationProposal.id == proposal_id).with_for_update())).scalar_one()
    return p, c


@router.post("/proposals/{proposal_id}/review")
async def review(proposal_id: UUID, body: DecisionIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Professor 2 approves (-> the Dean) or rejects (back to Professor 1, who may propose again). The proposer can never approve their own proposal."""
    p, c = await _load_proposal(db, proposal_id, user)
    if await _my_seat(db, c, user) != 2:
        raise HTTPException(403, "Only Professor 2 of this committee approves a proposal.")
    if p.status != "pending_review":
        raise HTTPException(409, "This proposal is not awaiting Professor 2.")
    if p.proposed_by == user.id:
        raise HTTPException(403, "The proposer cannot approve their own proposal.")
    remark = (body.remark or "").strip() or None
    if not body.approve and not remark:
        raise HTTPException(422, "A remark is required to reject a proposal.")
    p.status, p.reviewed_by, p.reviewed_at, p.review_remark = ("pending_dean" if body.approve else "rejected"), user.id, _now(), remark
    ug.audit(db, user, "ug.moderation.review_" + ("approve" if body.approve else "reject"), "ug_moderation_proposal", p.id, {"committee_id": str(c.id), "remark": remark})
    if body.approve:
        _notify_many(db, [d.id for d in await _deans(db, c.college_id)], "Moderation awaiting Dean approval", "A UG moderation proposal awaits your final approval.", c.id)
    else:
        _notify_many(db, [p.proposed_by], "Moderation proposal rejected", "Professor 2 rejected the moderation proposal.", c.id)
    await db.commit()
    return {"status": p.status}


@router.post("/proposals/{proposal_id}/dean")
async def dean_decision(proposal_id: UUID, body: DecisionIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*DEAN_ROLES))):
    """The Dean's final approval: the proposal becomes the batch's moderation (an earlier approved one is SUPERSEDED), the committee is `moderated` and the batch returns
    to the CoE to recompile and publish. A rejection returns it to the professors."""
    p, c = await _load_proposal(db, proposal_id, user)
    if p.status != "pending_dean":
        raise HTTPException(409, "This proposal is not awaiting the Dean.")
    if not _dean_covers(user, c.college_id):
        raise HTTPException(403, "Only the Dean of this college can approve.")
    remark = (body.remark or "").strip() or None
    if not body.approve:
        if not remark:
            raise HTTPException(422, "A remark is required to reject a proposal.")
        p.status, p.dean_by, p.dean_at, p.dean_remark = "rejected", user.id, _now(), remark
        ug.audit(db, user, "ug.moderation.dean_reject", "ug_moderation_proposal", p.id, {"committee_id": str(c.id), "remark": remark})
        _notify_many(db, [m.faculty_id for m in (await _active_members(db, c.id)).values()], "Moderation proposal rejected by the Dean", remark, c.id)
        await db.commit()
        return {"status": p.status}
    state = await _batch_counts(db, c)
    if state["frozen"]:
        raise HTTPException(409, "Results of this batch are already published; moderation can no longer change.")
    if state["legacy"] and not p.no_grace:
        raise HTTPException(409, _LEGACY_NO_GRACE)
    old = (await db.execute(select(UgModerationProposal).where(UgModerationProposal.committee_id == c.id, UgModerationProposal.status == "approved").with_for_update())).scalar_one_or_none()
    if old:
        old.status, old.closed_by, old.closed_at = "superseded", user.id, _now()
        p.supersedes_id = old.id
        await db.flush()
    now = _now()
    p.status, p.dean_by, p.dean_at, p.dean_remark = "approved", user.id, now, remark
    c.status, c.moderated_at = "moderated", now
    ug.audit(db, user, "ug.moderation.dean_approve", "ug_moderation_proposal", p.id, {"committee_id": str(c.id), "no_grace": p.no_grace,
             "offering_id": str(p.offering_id) if p.offering_id else None, "component": p.component, "marks": str(p.marks), "supersedes": str(old.id) if old else None,
             "remark": remark})
    _notify_many(db, await _coe_ids(db), "Moderation approved - recompile the batch", "The Dean approved the moderation of a UG batch: recompile and publish the results.", c.id)
    _notify_many(db, [m.faculty_id for m in (await _active_members(db, c.id)).values()], "Moderation approved by the Dean", "The moderation proposal was approved.", c.id)
    await db.commit()
    return {"status": p.status}


@router.post("/proposals/{proposal_id}/withdraw")
async def withdraw(proposal_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    p, c = await _load_proposal(db, proposal_id, user)
    if p.proposed_by != user.id:
        raise HTTPException(403, "Only the proposer can withdraw a proposal.")
    if p.status not in IN_FLIGHT:
        raise HTTPException(409, "Only a proposal awaiting approval can be withdrawn.")
    p.status, p.closed_by, p.closed_at = "withdrawn", user.id, _now()
    ug.audit(db, user, "ug.moderation.withdraw", "ug_moderation_proposal", p.id, {"committee_id": str(c.id)})
    await db.commit()
    return {"status": p.status}
