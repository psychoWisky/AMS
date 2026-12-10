"""PPW — Post-Graduate Programme of Work (Phase 1 foundation).

Scope, per this task's explicit instruction: student-owned draft/submit
lifecycle, the 4 required text fields, the 6-classification course plan with
informational credit totals, and a read-only Advisory-Committee/signature
preview. NO approval workflow, NO signing, NO notifications are implemented
here — see the model file's docstring and this task's investigation report
for the full reasoning.

RBAC: student self-only (create/view/edit/submit their own PPW); SUPER_ADMIN
gets unrestricted read, consistent with every other module's existing
convention. No HOD/Faculty/committee endpoints exist yet — Phase 1
explicitly excludes the approval chain.
"""
import logging
import random, string
import urllib.parse
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import List, Optional
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from pydantic import BaseModel, field_validator

from app.core.withdrawal import drop_withdrawn
from app.db.base import get_db
from app.core.revisions import mark_completed, mark_resubmitted
from app.core.config import settings
from app.core.master_otp import is_master_otp
from app.core.email import send_email
from app.core.dependencies import get_current_user, require_roles, require_incharge_academic_cell, find_role_holder_in_department
from app.models.user import User, UserRole, Program, Department
from app.models.course import Course
from app.models.academic import AcademicCalendar, Semester
from app.models.research import AdvisoryCommittee, CommitteeMember
from app.models.ppw import (
    Ppw, PpwCourse, PPW_CLASSIFICATIONS, PPW_CLASSIFICATION_LABELS,
    PpwApprovalCycle, PpwApprovalStage, PpwSignature, PPW_COMMITTEE_STAGE_ROLES,
)
# Reuse the same student-scope resolver as GET /courses rather than
# duplicating it a second time.
from app.api.v1.endpoints.courses import _resolve_student_scope
# Reuse the existing student->department resolver rather than duplicating it a
# third time (research.py, grading.py already each have their own copy of this
# exact one-liner join) — read-only import, research.py is not modified.
from app.api.v1.endpoints.research import _student_department_id
# PPW course-selection task — shared programme-level eligibility check
# (see app/core/student_scope.py's docstring for why this lives there).
from app.core.student_scope import (
    course_levels_for_student, course_open_to_student_level, INCHARGE_SCOPE_ROLES, incharge_scopes_held, incharge_can_access_program,
    resolve_student_program, reject_ug_student,
)
# Major/Minor/Supporting discipline validation (this task) — shared with
# Course Registration (enrollment.py); see its docstring for the full rules.
from app.core.classification import (
    ClassificationError, get_lpm_department_id, validate_major, validate_minor,
    validate_minor_supporting_exclusion, validate_supporting, validate_supporting_has_lpm,
)

router = APIRouter(prefix="/ppw", tags=["PPW"])
logger = logging.getLogger(__name__)

_ADMIN_ROLES = (UserRole.SUPER_ADMIN,)
# Incharge Academic Cell scope-split task (this revision) — SUPER_ADMIN/DPGS
# remain unconditionally global/unrestricted (unchanged). Incharge Academic
# Cell is NO LONGER in this unconditional tuple — it is handled separately,
# scoped to the caller's held (programme_group, faculty) scopes, in
# `_authorize_ppw_view`/`_resolve_my_stage`/`list_pending_approvals` below.
_GLOBAL_VIEW_ROLES = (UserRole.SUPER_ADMIN, UserRole.DPGS)
_APPROVER_ROLES = (UserRole.FACULTY, UserRole.HOD, *INCHARGE_SCOPE_ROLES, UserRole.DPGS)

# Fixed master OTP (BUSINESS_LOGIC.md AT.1, changed 2026-12-05 by the product owner): accepted for ANY PPW approver at any time —
# no OTP request needed — in EVERY environment, production included, alongside the real emailed OTP. It is NEVER returned by
# the API or shown in the UI. Every use is recorded as a PpwSignature row (who, which stage, when, IP).
# (the code itself now lives in settings.MASTER_OTP / .env — app/core/master_otp.py)


def _is_dev_mode() -> bool:
    return settings.ENVIRONMENT.strip().lower() != "production"


# PPW-level statuses corresponding to which stage_type is currently actionable
# (Section 6). Kept as a plain dict (not a class) — mirrors this file's existing
# preference for simple, inspectable constants over enums.
_PHASE_FOR_STAGE_TYPE = {
    "major_advisor": "major_advisor_pending",
    "committee_member": "committee_pending",
    "hod": "hod_pending",
    "incharge_academic_cell": "incharge_pending",
    "dpgs": "dpgs_pending",
}

# Fixed Advisory Committee endorsement rows for the PPW document (this task's
# confirmed document structure) -> CommitteeMember.role values. "Co-Major
# Advisor" is intentionally mapped to the LEGACY `co_major_advisor` value
# (BUSINESS_LOGIC.md M.5/Rule 29 confirms only 5 current member types —
# major_advisor, member_major, member_minor, supporting, member_of_others —
# "Co-Major Advisor" is not one of them, but research.py's own model docstring
# notes legacy rows may still carry it). This row will simply show "Not
# assigned" for any committee that (correctly, per current business rules)
# has no such member — never fabricated.
_ENDORSEMENT_ROWS = [
    ("Major Advisor", "major_advisor"),
    ("Co-Major Advisor", "co_major_advisor"),
    ("Member Major", "member_major"),
    ("Member Minor", "member_minor"),
    ("Supporting", "supporting"),
    ("Members from Others", "member_of_others"),
]


class PpwIn(BaseModel):
    """Manual discipline-selection task (this revision, AVFU-confirmed,
    supersedes the prior "Discipline-derivation task"): Major/Minor/
    Supporting Discipline are no longer inferred from selected courses at
    all — the student explicitly searches and selects each one from the
    authoritative `Department` records, and the chosen id is accepted here
    directly. `update_ppw` validates each supplied id references a real,
    active `Department` before writing it (never trusted blindly — an
    invalid/inactive id is rejected with `400`, never a raw FK
    `IntegrityError`). `field_of_investigation`/`research_title` remain
    freely editable, unchanged. A student may start a draft with any/all of
    these fields empty — non-emptiness of all five is enforced only at
    submit time (see submit_ppw)."""
    field_of_investigation: Optional[str] = None
    research_title: Optional[str] = None
    major_department_id: Optional[UUID] = None
    minor_department_id: Optional[UUID] = None
    supporting_department_id: Optional[UUID] = None


class PpwCourseIn(BaseModel):
    course_id: UUID
    classification: str

    @field_validator("classification")
    @classmethod
    def _valid_classification(cls, v: str) -> str:
        if v not in PPW_CLASSIFICATIONS:
            raise ValueError(f"classification must be one of: {', '.join(PPW_CLASSIFICATIONS)}")
        return v


_EDITABLE_STATUSES = ("draft", "reverted")


def _require_owner_and_draft(p: Ppw, user: User) -> None:
    """Name kept from Phase 1 (still called with require_draft=True at every
    existing call site) — now also permits the "reverted" status, per this
    task's explicit requirement that a student may edit again after any
    approver reverts their submission."""
    if p.student_id != user.id:
        raise HTTPException(404, "PPW not found.")
    if p.status not in _EDITABLE_STATUSES:
        raise HTTPException(400, "This PPW is under approval and can no longer be edited.")


_CYCLE_LOAD_OPTIONS = (
    selectinload(PpwApprovalCycle.stages).selectinload(PpwApprovalStage.committee_member).selectinload(CommitteeMember.faculty).selectinload(User.department),
    selectinload(PpwApprovalCycle.stages).selectinload(PpwApprovalStage.approver).selectinload(User.department),
)


async def _latest_cycle(ppw_id: UUID, db: AsyncSession) -> Optional[PpwApprovalCycle]:
    """The most recent cycle (active, or the last historical one if none is
    active) — used purely for DISPLAY. Action endpoints use `_get_active_cycle`
    instead, which requires status=='active' and 404s otherwise."""
    result = await db.execute(
        select(PpwApprovalCycle).options(*_CYCLE_LOAD_OPTIONS)
        .where(PpwApprovalCycle.ppw_id == ppw_id)
        .order_by(PpwApprovalCycle.cycle_number.desc()).limit(1)
    )
    return result.scalar_one_or_none()


async def _get_active_cycle(ppw_id: UUID, db: AsyncSession) -> PpwApprovalCycle:
    result = await db.execute(
        select(PpwApprovalCycle).options(*_CYCLE_LOAD_OPTIONS)
        .where(PpwApprovalCycle.ppw_id == ppw_id, PpwApprovalCycle.status == "active")
    )
    c = result.scalar_one_or_none()
    if not c:
        raise HTTPException(400, "This PPW has no active approval cycle.")
    return c


async def _resolve_my_stage(p: Ppw, cycle: PpwApprovalCycle, user: User, db: AsyncSession) -> PpwApprovalStage:
    """The SOLE authorization check for every approval action (Section 12) —
    the caller's own currently-eligible stage (status=='pending' AND matching
    the PPW's current phase) within the given ACTIVE cycle. Never a bare role
    match: Major Advisor/committee-member stages require
    CommitteeMember.faculty_id == the caller's own id; the HOD stage requires
    a LIVE department match, re-verified on every call (never trusting
    approver_id, which is only a seed-time hint)."""
    for stage in cycle.stages:
        if stage.status != "pending":
            continue
        if _PHASE_FOR_STAGE_TYPE.get(stage.stage_type) != p.status:
            continue
        if stage.stage_type in ("major_advisor", "committee_member"):
            if stage.committee_member and stage.committee_member.faculty_id == user.id:
                return stage
        elif stage.stage_type == "hod":
            if user.active_role == UserRole.HOD:
                dept_id = await _student_department_id(p.student_id, db)
                if dept_id and user.active_department_id and dept_id == user.active_department_id:
                    return stage
        elif stage.stage_type == "incharge_academic_cell":
            # Incharge Academic Cell scope-split task (this revision) — the
            # caller's active role must be one of the 4 scoped variants AND
            # the PPW's student's Programme must fall within the UNION of
            # scopes the caller holds (not just their currently-active one —
            # see `incharge_scopes_held`'s docstring). Fails closed via
            # `incharge_can_access_program` when the student's Programme has
            # no resolvable `faculty`/`level` classification.
            if user.active_role in INCHARGE_SCOPE_ROLES:
                # `p` here is a plain `db.get(Ppw, ...)` (no eager-loading at
                # any of this function's 3 call sites) — resolved via the
                # shared helper rather than `p.student.program`, which would
                # trigger an unsupported lazy load under this async session.
                student_program = await resolve_student_program(p.student_id, db)
                if incharge_can_access_program(incharge_scopes_held(user), student_program):
                    return stage
        elif stage.stage_type == "dpgs":
            if user.active_role == UserRole.DPGS:
                return stage
    raise HTTPException(403, "You have no pending PPW approval action.")


async def _authorize_ppw_view(p: Ppw, user: User, db: AsyncSession) -> None:
    """Who may READ a PPW: admins + the two global roles (unrestricted,
    Incharge Academic Cell task); the owning student; any faculty/research-
    supervisor who is the exact CommitteeMember behind ANY approval stage
    ever created for this PPW (so past-cycle approvers retain read access to
    what they signed); the student's current-department HOD. Mirrors
    research.py's `_authorize_committee_view` join-based style — never a
    bare role check."""
    if user.active_role in _GLOBAL_VIEW_ROLES:
        return
    if user.active_role in INCHARGE_SCOPE_ROLES:
        # Incharge Academic Cell scope-split task (this revision) — scoped
        # to the UNION of the caller's held scopes (see
        # `incharge_scopes_held`), never the unconditional global read the
        # single old role used to get. `p` arrives already eager-loaded with
        # `_PPW_LOAD_OPTIONS` at every call site of this function (unlike
        # `_resolve_my_stage`), so `p.student.program` is safe here.
        student_program = p.student.program if p.student else None
        if incharge_can_access_program(incharge_scopes_held(user), student_program):
            return
        raise HTTPException(404, "PPW not found.")
    if user.active_role == UserRole.STUDENT:
        if p.student_id == user.id:
            return
        raise HTTPException(404, "PPW not found.")
    if user.active_role == UserRole.FACULTY:
        result = await db.execute(
            select(PpwApprovalStage.id)
            .join(PpwApprovalCycle, PpwApprovalCycle.id == PpwApprovalStage.cycle_id)
            .join(CommitteeMember, CommitteeMember.id == PpwApprovalStage.committee_member_id)
            .where(PpwApprovalCycle.ppw_id == p.id, CommitteeMember.faculty_id == user.id)
            .limit(1)
        )
        if result.scalar_one_or_none():
            return
        raise HTTPException(404, "PPW not found.")
    if user.active_role == UserRole.HOD:
        dept_id = await _student_department_id(p.student_id, db)
        if dept_id and user.active_department_id and dept_id == user.active_department_id:
            return
        raise HTTPException(404, "PPW not found.")
    raise HTTPException(403, "Insufficient permissions.")


async def _committee_rows(p: Ppw, cycle: Optional[PpwApprovalCycle], db: AsyncSession) -> dict:
    """Reads the student's EXISTING AdvisoryCommittee/CommitteeMember rows
    live — no committee data is duplicated into PPW (Phase 1 instruction,
    unchanged). Overlays real PpwApprovalStage status from the most recent
    cycle (Phase 2) instead of Phase 1's hardcoded "pending" placeholder.
    Co-Major Advisor always reports "not_applicable" — that role is
    explicitly not implemented this phase, even if a legacy committee row
    exists (Section 10)."""
    result = await db.execute(
        select(AdvisoryCommittee)
        .options(selectinload(AdvisoryCommittee.members).selectinload(CommitteeMember.faculty).selectinload(User.department))
        .where(AdvisoryCommittee.student_id == p.student_id)
    )
    committee = result.scalar_one_or_none()
    members_by_role = {}
    if committee:
        for m in committee.members:
            members_by_role.setdefault(m.role, m)

    stage_by_committee_member_id = {}
    if cycle:
        for s in cycle.stages:
            if s.committee_member_id:
                stage_by_committee_member_id[s.committee_member_id] = s

    rows = []
    for label, role_value in _ENDORSEMENT_ROWS:
        m = members_by_role.get(role_value)
        if role_value == "co_major_advisor":
            sig_status, signed_at, is_current, remark = "not_applicable", None, False, None
        else:
            stage = stage_by_committee_member_id.get(m.id) if m else None
            if stage:
                sig_status = stage.status
                signed_at = stage.signed_at.isoformat() if stage.signed_at else None
                is_current = stage.status == "pending" and _PHASE_FOR_STAGE_TYPE.get(stage.stage_type) == p.status
                remark = stage.remark
            elif m:
                sig_status, signed_at, is_current, remark = "not_submitted", None, False, None
            else:
                sig_status, signed_at, is_current, remark = "not_applicable", None, False, None
        rows.append({
            "category": label,
            "faculty_name": m.faculty.full_name if m and m.faculty else None,
            "designation": m.faculty.designation if m and m.faculty else None,
            "department_name": (m.faculty.department.name if m and m.faculty and m.faculty.department else None),
            "signature_status": sig_status,
            "signed_at": signed_at,
            "is_current_stage": is_current,
            "remark": remark,
        })
    return {
        "committee_found": committee is not None,
        "cycle_number": cycle.cycle_number if cycle else None,
        "cycle_status": cycle.status if cycle else None,
        "revert_remark": cycle.revert_remark if cycle else None,
        "reverted_at": cycle.reverted_at.isoformat() if cycle and cycle.reverted_at else None,
        "rows": rows,
    }


def _hod_status(p: Ppw, cycle: Optional[PpwApprovalCycle]) -> dict:
    """HOD is not a CommitteeMember, so it is reported separately from the
    committee `rows` above (Section 10 — "HOD status dynamically... no longer
    pretend HOD is static")."""
    stage = next((s for s in cycle.stages if s.stage_type == "hod"), None) if cycle else None
    if not stage:
        return {"status": "not_submitted", "approver_name": None, "department_name": None, "signed_at": None, "is_current_stage": False, "remark": None}
    return {
        "status": stage.status,
        "approver_name": stage.approver.full_name if stage.approver else None,
        "department_name": stage.approver.department.name if stage.approver and stage.approver.department else None,
        "signed_at": stage.signed_at.isoformat() if stage.signed_at else None,
        "is_current_stage": stage.status == "pending" and _PHASE_FOR_STAGE_TYPE.get(stage.stage_type) == p.status,
        "remark": stage.remark,
    }


def _dpgs_status(p: Ppw, cycle: Optional[PpwApprovalCycle]) -> dict:
    """Mirrors `_hod_status` for the DPGS stage. DPGS IS a document signatory
    (Section 20) — `signed_at`/`approver_name` here are what the PPW document
    template's DPGS cell renders, replacing its previous "Not Yet
    Implemented" placeholder."""
    stage = next((s for s in cycle.stages if s.stage_type == "dpgs"), None) if cycle else None
    if not stage:
        return {"status": "not_submitted", "approver_name": None, "signed_at": None, "is_current_stage": False, "remark": None}
    return {
        "status": stage.status,
        "approver_name": stage.approver.full_name if stage.approver else None,
        "signed_at": stage.signed_at.isoformat() if stage.signed_at else None,
        "is_current_stage": stage.status == "pending" and _PHASE_FOR_STAGE_TYPE.get(stage.stage_type) == p.status,
        "remark": stage.remark,
    }


def _incharge_status(p: Ppw, cycle: Optional[PpwApprovalCycle]) -> dict:
    """Incharge Academic Cell is workflow-approval-only, never a document
    signatory (Section 19) — deliberately has no `signed_at` and feeds the
    JSON API only; ppw_document.html has no Incharge cell at all."""
    stage = next((s for s in cycle.stages if s.stage_type == "incharge_academic_cell"), None) if cycle else None
    if not stage:
        return {"status": "not_submitted", "approver_name": None, "is_current_stage": False, "remark": None}
    return {
        "status": stage.status,
        "approver_name": stage.approver.full_name if stage.approver else None,
        "is_current_stage": stage.status == "pending" and _PHASE_FOR_STAGE_TYPE.get(stage.stage_type) == p.status,
        "remark": stage.remark,
    }


def _student_header(student: User) -> dict:
    # Programme<->Department many-to-many redesign — Department is read
    # directly from User.department_id (student.department), never via
    # Program.department_id anymore (a Programme can now have many
    # Departments, so that inference is no longer valid).
    program = student.program if student else None
    department = student.department if student else None
    return {
        "student_name": student.full_name,
        "student_roll": student.student_roll,
        "program_name": program.name if program else None,
        "program_level": program.level if program else None,
        "department_name": department.name if department else None,
        # BUSINESS_LOGIC.md Open Question 28 precedent (research.py/courses.py) —
        # "College" has no confirmed data-model mapping; department.stream is
        # reused here as the same existing best-analogue, not asserted equivalent.
        "college_name": department.stream if department else None,
        "admission_year": student.admission_year,
    }


def _ppw_dict(p: Ppw) -> dict:
    by_class: dict[str, list[dict]] = {c: [] for c in PPW_CLASSIFICATIONS}
    for pc in sorted(p.courses, key=lambda x: (x.classification, x.sl_no)):
        by_class.setdefault(pc.classification, []).append({
            "id": str(pc.id),
            "sl_no": pc.sl_no,
            "course_id": str(pc.course_id),
            "course_number": pc.course.course_number if pc.course else None,
            "course_title": pc.course.title if pc.course else None,
            "credit_structure": pc.course.credit_structure if pc.course else None,
            "credits": pc.course.total_credits if pc.course else 0,
            # Discipline-derivation task (this revision) — `department_id`
            # added alongside the pre-existing `department_name` so the
            # frontend can compare against the student's own department
            # without a second lookup.
            "department_id": str(pc.course.department_id) if pc.course and pc.course.department_id else None,
            "department_name": pc.course.department.name if pc.course and pc.course.department else None,
        })
    # PPW credit-summary correction (this task's confirmed business
    # clarification): there is no fixed per-classification credit target.
    # `selected_credits` (per classification, below) and `total_credits`
    # (overall, below) are BOTH purely calculated from the actual credits of
    # the courses the student has selected — summed live from
    # `pc.course.total_credits` above, never from a hardcoded constant. They
    # are informational/display values only; no submission gate compares them
    # to anything (see submit_ppw's docstring, unchanged by this correction).
    classification_summary = []
    total_credits = 0
    for c in PPW_CLASSIFICATIONS:
        selected = sum(item["credits"] for item in by_class.get(c, []))
        total_credits += selected
        classification_summary.append({
            "classification": c,
            "label": PPW_CLASSIFICATION_LABELS[c],
            "selected_credits": selected,
            "courses": by_class.get(c, []),
        })

    # Manual discipline-selection task (this revision, AVFU-confirmed,
    # supersedes the prior "Discipline-derivation task") — Major/Minor/
    # Supporting Discipline are NO LONGER derived from selected courses at
    # all; they are read directly from the student's own explicit selection
    # (`Ppw.major_department_id`/`minor_department_id`/
    # `supporting_department_id`, eager-loaded via `_PPW_LOAD_OPTIONS`).
    # Deliberately independent of `by_class`/course classification above —
    # see PpwIn's and the model's own docstrings for why these are kept as
    # two conceptually separate concerns.
    major_discipline_name = p.major_department.name if p.major_department else None
    minor_discipline_name = p.minor_department.name if p.minor_department else None
    supporting_discipline_name = p.supporting_department.name if p.supporting_department else None

    return {
        "id": str(p.id),
        "student_id": str(p.student_id),
        "status": p.status,
        "field_of_investigation": p.field_of_investigation,
        "research_title": p.research_title,
        "major_department_id": str(p.major_department_id) if p.major_department_id else None,
        "minor_department_id": str(p.minor_department_id) if p.minor_department_id else None,
        "supporting_department_id": str(p.supporting_department_id) if p.supporting_department_id else None,
        "major_discipline_name": major_discipline_name,
        "minor_discipline_name": minor_discipline_name,
        "supporting_discipline_name": supporting_discipline_name,
        "submitted_at": p.submitted_at.isoformat() if p.submitted_at else None,
        "created_at": p.created_at.isoformat(),
        "updated_at": p.updated_at.isoformat(),
        "classifications": classification_summary,
        "total_credits": total_credits,
        "header": _student_header(p.student),
    }


_PPW_LOAD_OPTIONS = (
    selectinload(Ppw.student).selectinload(User.program),
    # Programme<->Department many-to-many redesign — student.department is
    # loaded directly (User.department_id), not via student.program.department
    # (Program no longer has a single Department to eager-load through).
    selectinload(Ppw.student).selectinload(User.department),
    selectinload(Ppw.courses).selectinload(PpwCourse.course).selectinload(Course.department),
    # Manual discipline-selection task (this revision).
    selectinload(Ppw.major_department),
    selectinload(Ppw.minor_department),
    selectinload(Ppw.supporting_department),
)


async def _get_owned_ppw(ppw_id: UUID, user: User, db: AsyncSession, require_draft: bool = False) -> Ppw:
    result = await db.execute(select(Ppw).options(*_PPW_LOAD_OPTIONS).where(Ppw.id == ppw_id))
    p = result.scalar_one_or_none()
    if not p:
        raise HTTPException(404, "PPW not found.")
    if user.active_role in _ADMIN_ROLES:
        return p
    await reject_ug_student(user, db)   # PPW is PG/PhD only
    if require_draft:
        _require_owner_and_draft(p, user)  # raises 404 (not owner) or 400 (not draft)
    elif p.student_id != user.id:
        raise HTTPException(404, "PPW not found.")
    return p


@router.get("/available-courses")
async def list_available_courses(
    classification: Optional[str] = None, department_id: Optional[UUID] = None,
    db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.STUDENT)),
):
    """Student-department is NO LONGER used to restrict which courses a
    student may add to their PPW (course-visibility change — a student may
    view/enroll in courses from ALL departments now, and PPW must reflect the
    same catalogue rather than silently staying department-locked once a
    student has legitimately enrolled in a course from another department;
    otherwise a student who enrolled in a Department B course via Enrollment
    could never add it to their own PPW). Still requires the student's
    Programme/Department to be configured at all (`_resolve_student_scope`
    fails closed to `[]` otherwise, matching GET /courses's own convention),
    and still only ever shows `status == "active"` courses — this widens WHO
    (which department) a course may belong to, not WHAT (course status) is
    shown. This does not touch PPW's approval/state-machine logic at all —
    only which courses populate the student's own selection list.

    PPW course-selection task (confirmed requirement): all-department
    visibility does NOT mean unrestricted academic-level visibility — a
    course must match the student's own Programme level (UG/PG/PhD, exact
    match, mirroring the identical check already used at enrollment time in
    courses.py/enrollment.py — see `course_level_matches`). This filter is
    applied here (list) AND independently re-validated in `add_ppw_course`
    (selection) — this list is display-only and is never trusted as the
    authorization boundary.

    Discipline-derivation task (this revision) — the optional `classification`
    query param makes this list classification-aware (Section 5's explicit
    requirement), purely for UX; `add_ppw_course` re-validates independently
    regardless of what this param was or whether it was even supplied:
    - major: only the student's own department.
    - minor: excludes the student's own department; if a Minor selection
      already exists, narrowed further to that exact department (a student
      already committed to one Minor department cannot browse others).
    - supporting: if the student has 0 Supporting selections so far, only
      LPM (guides the required "one from LPM" pick, picked first by
      construction); with 1 OR MORE already selected — any count, not just
      the old "exactly 1" — LPM + every department except the student's
      Major/Minor (expanded-selection task, this revision: the query logic
      below was already count-generic for this branch; only this comment's
      wording was stale).
    - research/seminar/compulsory/omitted: unchanged, no department filter.

    PPW Add Course dialog task (this revision) — the optional `department_id`
    is a genuine, INDEPENDENT filter (unlike Course Registration's
    classification dropdown, which is an identifier, not a filter): it is a
    plain AND-condition on top of whatever the `classification` narrowing
    above already computed. Like `classification`, this is display-only —
    `add_ppw_course` never trusts a client-supplied department for
    authorization; it always re-derives the course's actual department from
    the database row itself."""
    await reject_ug_student(user, db)   # PPW is PG/PhD only
    scope = await _resolve_student_scope(user, db)
    if not scope:
        return []
    q = (
        select(Course)
        .options(selectinload(Course.department))
        .where(Course.status == "active", Course.program_level.in_(course_levels_for_student(scope["level"])))
    )

    if classification in ("major", "minor", "supporting"):
        ppw_result = await db.execute(
            select(Ppw).options(*_PPW_LOAD_OPTIONS).where(Ppw.student_id == user.id)
        )
        existing_ppw = ppw_result.scalar_one_or_none()
        existing_courses = existing_ppw.courses if existing_ppw else []
        student_department_id = user.department_id

        # Minor–Supporting mutual-exclusion task (this revision) — UX-only
        # mirror of `validate_minor_supporting_exclusion` (the backend's own
        # `add_ppw_course` is the authoritative check; this list is purely
        # display, same convention as every other filter in this function):
        # a course already selected under the OTHER classification is simply
        # excluded from this classification's list, so the student is never
        # offered a choice `add_ppw_course` would reject anyway.
        existing_minor_course_ids = [pc.course_id for pc in existing_courses if pc.classification == "minor"]
        existing_supporting_course_ids = [pc.course_id for pc in existing_courses if pc.classification == "supporting"]

        if classification == "major":
            if student_department_id:
                q = q.where(Course.department_id == student_department_id)
        elif classification == "minor":
            existing_minor_dept_id = next(
                (pc.course.department_id for pc in existing_courses if pc.classification == "minor" and pc.course), None,
            )
            if existing_minor_dept_id:
                q = q.where(Course.department_id == existing_minor_dept_id)
            elif student_department_id:
                q = q.where(Course.department_id != student_department_id)
            if existing_supporting_course_ids:
                q = q.where(Course.id.not_in(existing_supporting_course_ids))
        elif classification == "supporting":
            lpm_department_id = await get_lpm_department_id(db)
            existing_supporting_dept_ids = [
                pc.course.department_id for pc in existing_courses if pc.classification == "supporting" and pc.course
            ]
            if len(existing_supporting_dept_ids) == 0:
                if lpm_department_id:
                    q = q.where(Course.department_id == lpm_department_id)
            else:
                existing_minor_dept_id = next(
                    (pc.course.department_id for pc in existing_courses if pc.classification == "minor" and pc.course), None,
                )
                exclude = {d for d in (student_department_id, existing_minor_dept_id) if d}
                if lpm_department_id:
                    conditions = [Course.department_id == lpm_department_id]
                    if exclude:
                        conditions.append(Course.department_id.not_in(exclude))
                    else:
                        conditions.append(Course.department_id.is_not(None))
                    q = q.where(or_(*conditions))
                elif exclude:
                    q = q.where(Course.department_id.not_in(exclude))
            if existing_minor_course_ids:
                q = q.where(Course.id.not_in(existing_minor_course_ids))

    if department_id:
        q = q.where(Course.department_id == department_id)

    result = await db.execute(q.order_by(Course.course_number))
    return [{
        "id": str(c.id), "course_number": c.course_number, "title": c.title,
        "credit_structure": c.credit_structure, "credits": c.total_credits,
        "department_id": str(c.department_id) if c.department_id else None,
        "department_name": c.department.name if c.department else None,
        "program_level": c.program_level,
    } for c in result.scalars().all()]


@router.post("", status_code=201)
async def create_ppw(db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.STUDENT))):
    await reject_ug_student(user, db)   # PPW is PG/PhD only
    existing = await db.execute(select(Ppw).where(Ppw.student_id == user.id))
    if existing.scalar_one_or_none():
        raise HTTPException(409, "You already have a PPW.")
    p = Ppw(student_id=user.id)
    db.add(p)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "You already have a PPW.")
    await db.refresh(p)
    return {"id": str(p.id), "message": "PPW draft created."}


async def _full_ppw_dict(p: Ppw, db: AsyncSession, viewer: User) -> dict:
    data = _ppw_dict(p)
    cycle = await _latest_cycle(p.id, db)
    data["committee"] = await _committee_rows(p, cycle, db)
    data["hod_approval"] = _hod_status(p, cycle)
    # Incharge Academic Cell task (this revision) — Incharge is approval-only
    # (never a signature); DPGS is now the real final signatory, replacing
    # the previous "not_implemented" placeholder.
    data["incharge_approval"] = _incharge_status(p, cycle)
    data["dpgs_approval"] = _dpgs_status(p, cycle)
    data["signatures"] = {"head": data["hod_approval"]["status"], "dpgs": data["dpgs_approval"]["status"]}
    data["is_editable"] = p.status in _EDITABLE_STATUSES and p.student_id == viewer.id
    return data


@router.get("/me")
async def get_my_ppw(db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.STUDENT))):
    await reject_ug_student(user, db)   # PPW is PG/PhD only
    result = await db.execute(select(Ppw).options(*_PPW_LOAD_OPTIONS).where(Ppw.student_id == user.id))
    p = result.scalar_one_or_none()
    if not p:
        raise HTTPException(404, "No PPW found. Create one first.")
    return await _full_ppw_dict(p, db, user)


_TRACK_STATUS_LABEL = {
    "major_advisor_pending": "Major Advisor approval pending", "committee_pending": "Committee approval pending",
    "hod_pending": "HOD approval pending", "incharge_pending": "Incharge Academic Cell approval pending",
    "dpgs_pending": "DPGS approval pending", "dpgs_approved": "Approved (DPGS)", "reverted": "Returned for correction",
    "draft": "Being revised by the student",
}
_TRACK_STAGE_LABEL = {"major_advisor": "Major Advisor", "committee_member": "Committee Member", "hod": "HOD",
                      "incharge_academic_cell": "Incharge Academic Cell", "dpgs": "DPGS"}


@router.get("/tracking")
async def track_ppws(
    q: Optional[str] = None, department_id: Optional[UUID] = None, program_id: Optional[UUID] = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(UserRole.STUDENT, UserRole.SUPER_ADMIN, *_APPROVER_ROLES)),
):
    """Approved PPW tracking (BUSINESS_LOGIC.md AT.2): every submitted PPW the caller may view (`_authorize_ppw_view`,
    the same rule as the detail and PDF). Only DPGS-approved ones carry details (approvers, revisions); the rest are
    status only. A draft never submitted is left out; one reopened by a revision stays (status "being revised").
    shortcut: authorizes per row in Python — fine for one university's PPW count; add SQL scoping if it grows."""
    from app.models.revision import OPEN_REVISION_STATUSES, RevisionRequest
    from app.core.revisions import STATUS_LABEL as REVISION_STATUS_LABEL
    query = (select(Ppw).options(*_PPW_LOAD_OPTIONS, selectinload(Ppw.approval_cycles).selectinload(PpwApprovalCycle.stages)
                                 .selectinload(PpwApprovalStage.approver))
             .where(Ppw.submitted_at.is_not(None)))
    if user.active_role == UserRole.STUDENT:
        query = query.where(Ppw.student_id == user.id)
    revisions: dict = {}
    for r in (await db.execute(select(RevisionRequest).where(RevisionRequest.module == "ppw"))).scalars().all():
        revisions.setdefault(r.target_id, []).append(r)
    needle = (q or "").strip().lower()
    rows = []
    for p in (await db.execute(query)).scalars().all():
        st = p.student
        if department_id and (not st or st.department_id != department_id):
            continue
        if program_id and (not st or st.program_id != program_id):
            continue
        if needle and not any(needle in (v or "").lower() for v in (st.full_name if st else None, st.student_roll if st else None, p.research_title)):
            continue
        try:
            await _authorize_ppw_view(p, user, db)
        except HTTPException:
            continue
        approved = p.status == "dpgs_approved"
        row = {
            "ppw_id": str(p.id), "student_name": st.full_name if st else None, "student_roll": st.student_roll if st else None,
            "department_name": st.department.name if st and st.department else None,
            "department_id": str(st.department_id) if st and st.department_id else None,
            "program_name": st.program.name if st and st.program else None,
            "program_id": str(st.program_id) if st and st.program_id else None,
            "research_title": p.research_title, "status": p.status, "status_label": _TRACK_STATUS_LABEL.get(p.status, p.status),
            "approved": approved, "submitted_at": p.submitted_at.isoformat() if p.submitted_at else None,
        }
        if approved:
            cycle = max((c for c in p.approval_cycles if c.status == "approved"), key=lambda c: c.cycle_number, default=None)
            revs = revisions.get(p.id, [])
            row.update({
                "approved_at": cycle.completed_at.isoformat() if cycle and cycle.completed_at else None,
                "approvers": [{"level": _TRACK_STAGE_LABEL.get(s.stage_type, s.stage_type), "name": s.approver.full_name if s.approver else None,
                               "at": s.signed_at.isoformat() if s.signed_at else None}
                              for s in sorted(cycle.stages, key=lambda s: s.sequence) if s.status == "approved"] if cycle else [],
                "revisions_approved": sum(1 for r in revs if r.status == "approved"),
                "open_revision": next(({"revision_number": r.revision_number, "status_label": REVISION_STATUS_LABEL.get(r.status, r.status)}
                                       for r in revs if r.status in OPEN_REVISION_STATUSES), None),
            })
        rows.append(row)
    rows.sort(key=lambda r: r.get("approved_at") or r["submitted_at"] or "", reverse=True)
    rows.sort(key=lambda r: not r["approved"])   # approved first, newest first within each group
    return rows


@router.get("/pending-approvals")
async def list_pending_approvals(
    db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*_APPROVER_ROLES)),
):
    """"My Approvals" inbox (Section 9). Faculty/research-supervisor: PPWs
    where the caller is the exact CommitteeMember behind their own currently-
    pending, currently-eligible stage in the ACTIVE cycle. HOD: PPWs in
    hod_pending whose student belongs to the caller's own department — the
    same live department-match rule used everywhere else in this module,
    never a stored value alone. Registered BEFORE the dynamic GET /{ppw_id}
    route below (fixed-path-before-dynamic-path convention, courses.py) so
    "/ppw/pending-approvals" is never swallowed by the {ppw_id}: UUID matcher."""
    rows: list[dict] = []
    if user.active_role == UserRole.FACULTY:
        result = await db.execute(
            select(PpwApprovalStage, PpwApprovalCycle, Ppw)
            .join(PpwApprovalCycle, PpwApprovalCycle.id == PpwApprovalStage.cycle_id)
            .join(Ppw, Ppw.id == PpwApprovalCycle.ppw_id)
            .join(CommitteeMember, CommitteeMember.id == PpwApprovalStage.committee_member_id)
            .options(
                selectinload(Ppw.student).selectinload(User.program),
                selectinload(Ppw.student).selectinload(User.department),
            )
            .where(
                PpwApprovalCycle.status == "active",
                PpwApprovalStage.status == "pending",
                CommitteeMember.faculty_id == user.id,
            )
        )
        for stage, cycle, p in result.all():
            if _PHASE_FOR_STAGE_TYPE.get(stage.stage_type) != p.status:
                continue  # not yet this stage's turn (e.g. a committee-member stage before MA has approved)
            student = p.student
            program = student.program if student else None
            # Programme<->Department many-to-many redesign — read directly
            # from the student's own department, not via Program.
            department = student.department if student else None
            rows.append({
                "ppw_id": str(p.id), "student_name": student.full_name if student else None,
                "student_roll": student.student_roll if student else None,
                "student_email": student.email if student else None,
                "research_title": p.research_title, "status": p.status,
                "stage_type": stage.stage_type, "submitted_at": cycle.submitted_at.isoformat(),
                "department_name": department.name if department else None,
                "program_name": program.name if program else None,
            })
    elif user.active_role == UserRole.HOD:
        if not user.active_department_id:
            return []
        result = await db.execute(
            select(PpwApprovalStage, PpwApprovalCycle, Ppw)
            .join(PpwApprovalCycle, PpwApprovalCycle.id == PpwApprovalStage.cycle_id)
            .join(Ppw, Ppw.id == PpwApprovalCycle.ppw_id)
            .join(User, User.id == Ppw.student_id)
            .options(
                selectinload(Ppw.student).selectinload(User.program),
                selectinload(Ppw.student).selectinload(User.department),
            )
            .where(
                PpwApprovalCycle.status == "active",
                PpwApprovalStage.status == "pending",
                PpwApprovalStage.stage_type == "hod",
                Ppw.status == "hod_pending",
                # Programme<->Department many-to-many redesign — the student's
                # OWN department_id is now the authoritative field (never
                # inferred via their Programme's department anymore, since a
                # Programme can have many Departments).
                User.department_id == user.active_department_id,
            )
        )
        for stage, cycle, p in result.all():
            student = p.student
            program = student.program if student else None
            department = student.department if student else None
            rows.append({
                "ppw_id": str(p.id), "student_name": student.full_name if student else None,
                "student_roll": student.student_roll if student else None,
                "student_email": student.email if student else None,
                "research_title": p.research_title, "status": p.status,
                "stage_type": stage.stage_type, "submitted_at": cycle.submitted_at.isoformat(),
                "department_name": department.name if department else None,
                "program_name": program.name if program else None,
            })
    elif user.active_role in (*INCHARGE_SCOPE_ROLES, UserRole.DPGS):
        # Incharge Academic Cell scope-split task (this revision) — DPGS
        # stays unconditionally global (unchanged). Incharge Academic Cell
        # is additionally filtered, in Python after the fetch (inbox result
        # sets are small), to the UNION of (programme_group, faculty) scopes
        # the caller holds — never just whichever single scope happens to be
        # their active role right now (see `incharge_scopes_held`).
        stage_type = "dpgs" if user.active_role == UserRole.DPGS else "incharge_academic_cell"
        expected_status = _PHASE_FOR_STAGE_TYPE[stage_type]
        scopes = incharge_scopes_held(user) if user.active_role in INCHARGE_SCOPE_ROLES else None
        result = await db.execute(
            select(PpwApprovalStage, PpwApprovalCycle, Ppw)
            .join(PpwApprovalCycle, PpwApprovalCycle.id == PpwApprovalStage.cycle_id)
            .join(Ppw, Ppw.id == PpwApprovalCycle.ppw_id)
            .options(
                selectinload(Ppw.student).selectinload(User.program),
                selectinload(Ppw.student).selectinload(User.department),
            )
            .where(
                PpwApprovalCycle.status == "active",
                PpwApprovalStage.status == "pending",
                PpwApprovalStage.stage_type == stage_type,
                Ppw.status == expected_status,
            )
        )
        for stage, cycle, p in result.all():
            student = p.student
            program = student.program if student else None
            if scopes is not None and not incharge_can_access_program(scopes, program):
                continue
            department = student.department if student else None
            rows.append({
                "ppw_id": str(p.id), "student_name": student.full_name if student else None,
                "student_roll": student.student_roll if student else None,
                "student_email": student.email if student else None,
                "research_title": p.research_title, "status": p.status,
                "stage_type": stage.stage_type, "submitted_at": cycle.submitted_at.isoformat(),
                "department_name": department.name if department else None,
                "program_name": program.name if program else None,
            })
    return await drop_withdrawn(db, rows)


@router.get("/{ppw_id}")
async def get_ppw(ppw_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    result = await db.execute(select(Ppw).options(*_PPW_LOAD_OPTIONS).where(Ppw.id == ppw_id))
    p = result.scalar_one_or_none()
    if not p:
        raise HTTPException(404, "PPW not found.")
    await _authorize_ppw_view(p, user, db)
    return await _full_ppw_dict(p, db, user)


@router.patch("/{ppw_id}")
async def update_ppw(
    ppw_id: UUID, body: PpwIn, db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(UserRole.STUDENT)),
):
    p = await _get_owned_ppw(ppw_id, user, db, require_draft=True)
    updates = body.model_dump(exclude_none=True)
    # Manual discipline-selection task (this revision) — each supplied
    # discipline id is validated server-side against the real, ACTIVE
    # `Department` table before being written; never trusted blindly, and
    # never left to surface as a raw FK `IntegrityError`. Deliberately NOT
    # checked against any selected course's department — see PpwIn's
    # docstring and this module's own `PpwCourseIn`/`add_ppw_course`
    # handling, which remain the single, separate source of truth for
    # course-classification department rules.
    for field in ("major_department_id", "minor_department_id", "supporting_department_id"):
        if field in updates:
            dept = await db.get(Department, updates[field])
            if not dept or not dept.is_active:
                raise HTTPException(400, f"{field.replace('_', ' ').title()} does not reference a valid, active department.")
    for k, v in updates.items():
        setattr(p, k, v)
    await db.commit()
    return {"message": "PPW updated."}


@router.post("/{ppw_id}/courses", status_code=201)
async def add_ppw_course(
    ppw_id: UUID, body: PpwCourseIn, db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(UserRole.STUDENT)),
):
    p = await _get_owned_ppw(ppw_id, user, db, require_draft=True)
    course = await db.get(Course, body.course_id)
    if not course:
        raise HTTPException(404, "Course not found.")

    # PPW course-selection task — the authoritative programme-level check.
    # GET /ppw/available-courses already filters to the student's level, but
    # that list is display-only; the API remains authoritative here against a
    # direct POST with an arbitrary course_id. The student's own level is
    # resolved server-side (_resolve_student_scope, from the authenticated
    # user's own User row) and is never taken from the request body — there
    # is no department_id/program_id/program_level field on PpwCourseIn to
    # begin with, so none of those can be client-supplied for authorization.
    scope = await _resolve_student_scope(user, db)
    if not scope:
        raise HTTPException(403, "Your academic program is not configured; contact administration.")
    if not course_open_to_student_level(course.program_level, scope["level"]):   # AY: PhD students also get PG courses
        raise HTTPException(403, "This course is not available to your programme level.")

    # Major/Minor/Supporting discipline task (this revision) — the
    # authoritative backend check. `course.department_id` is read from the
    # DB record itself (never client-supplied — `PpwCourseIn` has no
    # department field at all), and the student's own department comes from
    # their authenticated `user` row, never the request body. `p.courses`
    # is already loaded with `course.department` (see `_PPW_LOAD_OPTIONS`),
    # so every existing selection's department is available with no extra
    # query.
    student_department_id = user.department_id
    existing_minor_dept_id = next(
        (pc.course.department_id for pc in p.courses if pc.classification == "minor" and pc.course), None,
    )
    # Minor–Supporting mutual-exclusion task (this revision) — tracked by
    # Course.id (never offering/department/title). PPW adds one course per
    # call, so only EXISTING selections need checking (no within-request
    # batch concern, unlike Course Registration's `register_courses`).
    existing_minor_course_ids = {pc.course_id for pc in p.courses if pc.classification == "minor"}
    existing_supporting_course_ids = {pc.course_id for pc in p.courses if pc.classification == "supporting"}
    try:
        if body.classification == "major":
            validate_major(course.department_id, student_department_id)
        elif body.classification == "minor":
            validate_minor(course.department_id, student_department_id, existing_minor_dept_id)
            validate_minor_supporting_exclusion(
                body.course_id, "minor", existing_minor_course_ids, existing_supporting_course_ids,
            )
        elif body.classification == "supporting":
            lpm_department_id = await get_lpm_department_id(db)
            major_department_id = student_department_id  # Major Discipline is always the student's own department
            validate_supporting(course.department_id, lpm_department_id, major_department_id, existing_minor_dept_id)
            validate_minor_supporting_exclusion(
                body.course_id, "supporting", existing_minor_course_ids, existing_supporting_course_ids,
            )
        # research/seminar/compulsory: no department restriction — unchanged.
    except ClassificationError as exc:
        raise HTTPException(400, str(exc))

    count_result = await db.execute(select(PpwCourse).where(PpwCourse.ppw_id == ppw_id, PpwCourse.classification == body.classification))
    next_sl_no = len(count_result.scalars().all()) + 1

    pc = PpwCourse(ppw_id=ppw_id, course_id=body.course_id, classification=body.classification, sl_no=next_sl_no)
    db.add(pc)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "This course has already been added to your PPW.")

    # Manual discipline-selection task (this revision) — Major/Minor/
    # Supporting Discipline are no longer derived from course selection, so
    # the reload-and-recompute step this used to require here was removed.
    return {"id": str(pc.id), "message": "Course added."}


@router.delete("/{ppw_id}/courses/{ppw_course_id}", status_code=204)
async def remove_ppw_course(
    ppw_id: UUID, ppw_course_id: UUID, db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(UserRole.STUDENT)),
):
    p = await _get_owned_ppw(ppw_id, user, db, require_draft=True)
    pc = await db.get(PpwCourse, ppw_course_id)
    if not pc or pc.ppw_id != ppw_id:
        raise HTTPException(404, "Selected course not found on this PPW.")
    await db.delete(pc)
    await db.commit()
    # Manual discipline-selection task (this revision) — Major/Minor/
    # Supporting Discipline are no longer derived from course selection, so
    # the reload-and-recompute step this used to require here was removed.


@router.patch("/{ppw_id}/submit")
async def submit_ppw(
    ppw_id: UUID, db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(UserRole.STUDENT)),
):
    """HARD validation (submission-blocking): `field_of_investigation`/
    `research_title` must be non-empty TEXT, and — manual discipline-
    selection task, this revision — `major_department_id`/
    `minor_department_id`/`supporting_department_id` must each be SET
    (supersedes the prior `minor_field`/`supporting_field` text-non-empty
    check, which is now meaningless: nothing writes those two columns
    anymore). These are explicitly confirmed "required fields" (Section 1).

    NOT hard-validated: credit totals. PPW credit-summary correction
    (confirmed business clarification): there is no fixed per-classification
    or overall credit target at all — `selected_credits`/`total_credits` in
    `_ppw_dict` are purely calculated from the student's actually-selected
    courses and are informational/display only; no submission gate compares
    them to anything, and none should be added. Course selections themselves
    are otherwise unvalidated beyond Phase 1's existing rules plus the
    programme-level eligibility check in `add_ppw_course` (no new
    course-selection rule is introduced by this correction).

    Phase 2 (this task): also seeds a brand-new PpwApprovalCycle + its stages
    (Major Advisor, one per actually-accepted applicable committee member,
    HOD) and advances Ppw.status to "major_advisor_pending". Works
    identically whether this is a first submission (status=='draft') or a
    resubmission after a revert (status=='reverted') — both produce a new
    cycle_number, and the prior cycle (if any) is left untouched in the
    database for audit (explicit instruction: never delete approval history).
    Everything below is added to the session but not committed until the
    single `db.commit()` at the end, so a failure partway through leaves NO
    partial cycle/stage rows behind (Section 7's atomicity requirement) —
    consistent with this file's existing add-then-commit-once convention."""
    p = await _get_owned_ppw(ppw_id, user, db, require_draft=True)

    missing = [
        label for field, label in [
            (p.field_of_investigation and p.field_of_investigation.strip(), "Field of investigation"),
            (p.major_department_id, "Major Discipline"),
            (p.minor_department_id, "Minor Discipline"),
            (p.supporting_department_id, "Supporting Discipline"),
            (p.research_title and p.research_title.strip(), "Research title"),
        ] if not field
    ]
    if missing:
        raise HTTPException(400, f"Please complete the following before submitting: {', '.join(missing)}.")

    # Expanded-selection task (this revision) — "at least one Supporting
    # selection must be from LPM" is checked HERE, once, at the completion
    # checkpoint (PPW submission) — never per-add (`add_ppw_course`), since a
    # student adding Supporting courses one at a time must not be blocked
    # mid-way through. A student with zero Supporting selections is
    # unaffected (Supporting remains optional). See classification.py's
    # `validate_supporting_has_lpm` docstring for the full reasoning.
    supporting_dept_ids = [pc.course.department_id for pc in p.courses if pc.classification == "supporting" and pc.course]
    lpm_department_id = await get_lpm_department_id(db)
    try:
        validate_supporting_has_lpm(supporting_dept_ids, lpm_department_id)
    except ClassificationError as exc:
        raise HTTPException(400, str(exc))

    committee_result = await db.execute(
        select(AdvisoryCommittee)
        .options(selectinload(AdvisoryCommittee.members))
        .where(AdvisoryCommittee.student_id == user.id)
    )
    committee = committee_result.scalar_one_or_none()
    ma = next((m for m in committee.members if m.role == "major_advisor"), None) if committee else None
    # "Major Advisor having accepted" — the same interpretation already
    # established for Course Registration eligibility
    # (core/dependencies.py::require_advisory_committee_established), reused
    # here rather than inventing a second, possibly-inconsistent rule for
    # what "available" means (Section 7.9's explicit safe-rejection instruction).
    if not ma or ma.accepted is not True:
        raise HTTPException(
            400,
            "Your Advisory Committee's Major Advisor must be assigned and must have accepted before you can submit your PPW.",
        )

    # PPW -> Advisory Committee Research Title synchronization (confirmed AVFU
    # rule): the PPW Research Title is the AUTHORITATIVE Research Title for the
    # student's Advisory Committee from this point on, and is allowed to
    # overwrite whatever title the committee already had (including one set at
    # Advisory Committee creation, or from a prior PPW submission). Submission
    # is the correct sync point, not `update_ppw`/creation: `research_title`
    # is only guaranteed non-blank here (the hard validation immediately
    # above), whereas a draft/reverted-but-not-yet-resubmitted edit is
    # provisional and should not overwrite the committee's title. `committee`
    # is the exact row just resolved above via `AdvisoryCommittee.student_id
    # == user.id` (the authenticated caller's own id, never a client-supplied
    # committee id) and is already guaranteed non-None by the accepted-Major-
    # Advisor check above — so this can never touch another student's
    # committee, and never needs a fresh/duplicate lookup.
    committee.research_title = p.research_title

    applicable_members = [m for m in committee.members if m.role in PPW_COMMITTEE_STAGE_ROLES and m.accepted is True]

    dept_id = await _student_department_id(user.id, db)
    hod_id = None
    if dept_id:
        # Multi-role/multi-department task (this revision) — resolved via
        # UserRoleAssignment, not User.role/department_id (a HOD's
        # assignment department can now differ from that scalar column).
        hod_id = await find_role_holder_in_department(UserRole.HOD, dept_id, db)

    last_cycle_result = await db.execute(
        select(func.max(PpwApprovalCycle.cycle_number)).where(PpwApprovalCycle.ppw_id == p.id)
    )
    next_cycle_number = (last_cycle_result.scalar() or 0) + 1

    now = datetime.now(timezone.utc)
    cycle = PpwApprovalCycle(ppw_id=p.id, cycle_number=next_cycle_number, status="active", submitted_at=now)
    db.add(cycle)
    await db.flush()  # need cycle.id for the stages below

    sequence = 1
    db.add(PpwApprovalStage(cycle_id=cycle.id, sequence=sequence, stage_type="major_advisor", committee_member_id=ma.id))
    sequence += 1
    for m in applicable_members:
        db.add(PpwApprovalStage(cycle_id=cycle.id, sequence=sequence, stage_type="committee_member", committee_member_id=m.id))
        sequence += 1
    db.add(PpwApprovalStage(cycle_id=cycle.id, sequence=sequence, stage_type="hod", approver_id=hod_id))
    sequence += 1
    # Incharge Academic Cell / DPGS task — both are global roles, so unlike
    # the HOD stage there is no department-resolved approver to seed here;
    # `_resolve_my_stage` matches them purely by active_role (Section 19/20).
    db.add(PpwApprovalStage(cycle_id=cycle.id, sequence=sequence, stage_type="incharge_academic_cell"))
    sequence += 1
    db.add(PpwApprovalStage(cycle_id=cycle.id, sequence=sequence, stage_type="dpgs"))

    p.status = "major_advisor_pending"
    p.submitted_at = now
    await mark_resubmitted(db, "ppw", p.id, user)   # a revised PPW re-entering the chain (BUSINESS_LOGIC.md AS)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "This PPW already has an active approval cycle.")
    return {"message": "PPW submitted for approval.", "status": p.status, "submitted_at": p.submitted_at.isoformat()}


# ── Phase 2: Advisory Committee approval workflow ───────────────────────────

class ApproveIn(BaseModel):
    otp: Optional[str] = None   # required for every stage, Incharge included (AT.1); checked in approve_ppw_stage

class RevertIn(BaseModel):
    remark: str


def _send_ppw_otp_email(to: str, otp_code: str) -> bool:
    return send_email(
        to, "AVFU AMS — PPW Approval OTP",
        f"Your OTP for Programme of Work (PPW) approval is: {otp_code}\n\nThis code is valid for 10 minutes. "
        "If you did not request this, you can safely ignore this email.",
    )


@router.get("/{ppw_id}/approval/otp")
async def request_ppw_approval_otp(
    ppw_id: UUID, db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(*_APPROVER_ROLES)),
):
    """Students may never reach this endpoint — require_roles excludes
    UserRole.STUDENT entirely (Section 12's explicit requirement), independent
    of any stage-matching logic below."""
    p = await db.get(Ppw, ppw_id)
    if not p:
        raise HTTPException(404, "PPW not found.")
    cycle = await _get_active_cycle(p.id, db)
    stage = await _resolve_my_stage(p, cycle, user, db)

    otp_code = "".join(random.choices(string.digits, k=6))
    sig = PpwSignature(
        approval_stage_id=stage.id, user_id=user.id, otp_code=otp_code,
        otp_expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    db.add(sig)
    await db.commit()
    if not _send_ppw_otp_email(user.email, otp_code) and not _is_dev_mode():
        raise HTTPException(502, "The OTP email could not be sent. Please try again or contact the administrator.")
    return {"message": "OTP sent to your email. It is valid for 10 minutes.", "expires_in_minutes": 10}   # the OTP itself is never returned


async def _verify_and_consume_otp(stage: PpwApprovalStage, user: User, otp: str, request: Request, db: AsyncSession) -> None:
    now = datetime.now(timezone.utc)
    if is_master_otp(otp):
        db.add(PpwSignature(approval_stage_id=stage.id, user_id=user.id, otp_code=None, otp_used=True, verified_at=now,
                            ip_address=request.client.host if request.client else None))
        return
    sig_result = await db.execute(
        select(PpwSignature).where(
            PpwSignature.approval_stage_id == stage.id,
            PpwSignature.user_id == user.id,
            PpwSignature.otp_used == False,
            PpwSignature.otp_expires_at > now,
        ).order_by(PpwSignature.created_at.desc()).limit(1)
    )
    sig = sig_result.scalar_one_or_none()
    if not sig:
        raise HTTPException(400, "No valid OTP found. Please request a new OTP.")
    if otp != sig.otp_code:
        raise HTTPException(400, "Invalid OTP.")
    sig.otp_used = True
    sig.verified_at = now
    sig.ip_address = request.client.host if request.client else None


@router.post("/{ppw_id}/approval/approve")
async def approve_ppw_stage(
    ppw_id: UUID, body: ApproveIn, request: Request, db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(*_APPROVER_ROLES)),
):
    p = await db.get(Ppw, ppw_id)
    if not p:
        raise HTTPException(404, "PPW not found.")
    cycle = await _get_active_cycle(p.id, db)
    stage = await _resolve_my_stage(p, cycle, user, db)

    now = datetime.now(timezone.utc)
    # Incharge Academic Cell task (Section 19/22) — Incharge approval is an
    # AMS workflow action only, never a document signature: no OTP is
    # required and `signed_at` is deliberately left NULL so it can never be
    # mistaken for a signing event (see `_incharge_status`/the PPW document
    # template, which has no Incharge cell at all). Every other stage type
    # (major_advisor/committee_member/hod/dpgs) is unchanged — still a real,
    # OTP-verified signature.
    # BUSINESS_LOGIC.md AT.1 (2026-11-27): the Incharge Academic Cell now verifies an OTP like every other stage.
    # It is still not a document signatory (the PPW document has no Incharge cell); `signed_at` records the
    # verified approval time.
    await _verify_and_consume_otp(stage, user, body.otp or "", request, db)
    stage.status = "approved"
    stage.approver_id = user.id
    stage.signed_at = now
    await db.flush()

    # Lock the cycle row for the remainder of this transaction so a
    # concurrently-committing sibling approval (e.g. two committee members
    # finishing at nearly the same instant) cannot both observe "not all
    # committee stages done yet" and neither triggers the hod_pending
    # transition (Section 13's explicit concurrency requirement). Re-read
    # stage statuses AFTER acquiring the lock, not from the possibly-stale
    # `cycle` object loaded before this request began.
    await db.execute(select(PpwApprovalCycle.id).where(PpwApprovalCycle.id == cycle.id).with_for_update())
    fresh_result = await db.execute(select(PpwApprovalStage).where(PpwApprovalStage.cycle_id == cycle.id))
    fresh_stages = fresh_result.scalars().all()

    if stage.stage_type == "major_advisor":
        committee_stages = [s for s in fresh_stages if s.stage_type == "committee_member"]
        p.status = "hod_pending" if not committee_stages else "committee_pending"
    elif stage.stage_type == "committee_member":
        committee_stages = [s for s in fresh_stages if s.stage_type == "committee_member"]
        if all(s.status == "approved" for s in committee_stages):
            p.status = "hod_pending"
    elif stage.stage_type == "hod":
        # Incharge Academic Cell task — HOD approval no longer terminates the
        # cycle; it now continues to the two global roles above HOD.
        p.status = "incharge_pending"
    elif stage.stage_type == "incharge_academic_cell":
        p.status = "dpgs_pending"
    elif stage.stage_type == "dpgs":
        p.status = "dpgs_approved"
        await mark_completed(db, "ppw", p.id, user)
        cycle_row = await db.get(PpwApprovalCycle, cycle.id)
        cycle_row.status = "approved"
        cycle_row.completed_at = now

    await db.commit()
    return {"message": f"{stage.stage_type.replace('_', ' ').title()} stage approved.", "ppw_status": p.status}


@router.post("/{ppw_id}/approval/revert")
async def revert_ppw_stage(
    ppw_id: UUID, body: RevertIn, db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(*_APPROVER_ROLES)),
):
    if not body.remark or not body.remark.strip():
        raise HTTPException(400, "A remark is required when reverting.")

    p = await db.get(Ppw, ppw_id)
    if not p:
        raise HTTPException(404, "PPW not found.")
    cycle = await _get_active_cycle(p.id, db)
    stage = await _resolve_my_stage(p, cycle, user, db)

    now = datetime.now(timezone.utc)
    # Lock the cycle for the same reason as approve_ppw_stage — prevents a
    # revert racing a concurrent approval on a sibling stage.
    await db.execute(select(PpwApprovalCycle.id).where(PpwApprovalCycle.id == cycle.id).with_for_update())

    stage.status = "reverted"
    stage.remark = body.remark
    stage.signed_at = now

    cycle_row = await db.get(PpwApprovalCycle, cycle.id)
    cycle_row.status = "reverted"
    cycle_row.reverted_at = now
    cycle_row.revert_remark = body.remark

    p.status = "reverted"
    await db.commit()
    return {"message": "PPW reverted to the student for correction.", "ppw_status": p.status}


# ── Phase 3: Official PPW Document / PDF generation ─────────────────────────
# AMS-owned Jinja2 + Playwright/Chromium pipeline (app/utils/pdf.py). No eFMS
# code is imported anywhere in this section — eFMS's own html_pdf.py/
# doc_convert.py are a separate project's files and are not referenced.
#
# Deliberately reuses _full_ppw_dict/_committee_rows/_hod_status as-is rather
# than re-querying/re-deriving approval state a second time — the document
# must always show exactly what GET /ppw/{id} already shows (same latest
# cycle, same signature statuses), never a second, potentially-diverging
# computation.

# Official document classification letters (this task's confirmed A-F
# mapping) — presentation-only, deliberately NOT written back onto
# PpwCourse.classification (which stays the plain word values it already
# used before this phase; see PPW_CLASSIFICATIONS in models/ppw.py).
_DOCUMENT_CLASSIFICATION_LETTERS = {
    "major": "A", "minor": "B", "supporting": "C",
    "research": "D", "seminar": "E", "compulsory": "F",
}

_TEMPLATES_DIR = Path(__file__).resolve().parents[3] / "templates"
_jinja_env = None  # lazily constructed — see _render_document_html


def _render_document_html(context: dict) -> str:
    """Renders the PPW document template. Jinja2 environment is created
    lazily and cached at module level (import cost only, not per-request)."""
    global _jinja_env
    if _jinja_env is None:
        from jinja2 import Environment, FileSystemLoader, select_autoescape
        _jinja_env = Environment(
            loader=FileSystemLoader(str(_TEMPLATES_DIR)),
            autoescape=select_autoescape(["html"]),
        )
    template = _jinja_env.get_template("ppw_document.html")
    return template.render(**context)


async def _current_academic_context(db: AsyncSession) -> dict:
    """Academic year/semester for the official document header.

    AMS has no per-student semester/academic-year assignment anywhere in the
    schema (no FK from User/Ppw to AcademicCalendar or Semester) — the only
    authoritative academic-year data in AMS is the admin-managed
    AcademicCalendar/Semester tables (academic_calendar.py), each with a
    `status` field the admin sets via PATCH .../status. This reads whichever
    calendar/semester the admin has marked "active" — never derived from
    today's date, never hardcoded, and never a per-student value (none
    exists to read).

    AMS's existing data was found (during this phase's testing) to allow
    MULTIPLE AcademicCalendar rows to be simultaneously "active" — nothing in
    academic_calendar.py enforces "at most one active calendar" today. Per
    explicit product decision for this phase: when more than one is active,
    the most recently STARTING one (max start_date) is treated as current —
    deterministic, but does not fix the underlying data-quality gap (multiple
    active calendars remain possible and are not validated against here).
    Same tie-break applied to Semester within the chosen calendar. If no
    calendar is currently marked active, both fields are None and the
    document renders "-" rather than fabricating a value.
    """
    cal_result = await db.execute(
        select(AcademicCalendar).where(AcademicCalendar.status == "active").order_by(AcademicCalendar.start_date.desc()).limit(1)
    )
    calendar = cal_result.scalar_one_or_none()
    semester_name = None
    if calendar:
        sem_result = await db.execute(
            select(Semester).where(Semester.calendar_id == calendar.id, Semester.status == "active")
            .order_by(Semester.start_date.desc()).limit(1)
        )
        sem = sem_result.scalar_one_or_none()
        semester_name = sem.name if sem else None
    return {"academic_year": calendar.academic_year if calendar else None, "semester_name": semester_name}


def _pretty_timestamp(iso_value: str | None) -> str | None:
    if not iso_value:
        return None
    try:
        return datetime.fromisoformat(iso_value).strftime("%d-%b-%Y %H:%M")
    except ValueError:
        return iso_value


async def _build_document_context(p: Ppw, db: AsyncSession, viewer: User) -> dict:
    data = await _full_ppw_dict(p, db, viewer)
    for c in data["classifications"]:
        c["letter"] = _DOCUMENT_CLASSIFICATION_LETTERS[c["classification"]]
    for row in data["committee"]["rows"]:
        row["signed_at"] = _pretty_timestamp(row["signed_at"])
    data["hod_approval"]["signed_at"] = _pretty_timestamp(data["hod_approval"]["signed_at"])
    data["dpgs_approval"]["signed_at"] = _pretty_timestamp(data["dpgs_approval"]["signed_at"])
    academic = await _current_academic_context(db)

    from app.utils.pdf import get_logo_data_uri
    return {
        "ppw": data,
        "academic_year": academic["academic_year"],
        "semester_name": academic["semester_name"],
        "logo_data_uri": get_logo_data_uri(),
        "generated_at": datetime.now(timezone.utc),
    }


@router.get("/{ppw_id}/document")
async def get_ppw_document(
    ppw_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user),
):
    """Official PPW document as a PDF — reuses `_authorize_ppw_view` (the
    same viewer rules as GET /ppw/{id}) and the same latest-cycle approval
    data every other PPW response already exposes. A draft PPW has no
    approval state worth documenting yet, so generation is refused (400)
    until at least one submission has happened."""
    result = await db.execute(select(Ppw).options(*_PPW_LOAD_OPTIONS).where(Ppw.id == ppw_id))
    p = result.scalar_one_or_none()
    if not p:
        raise HTTPException(404, "PPW not found.")
    await _authorize_ppw_view(p, user, db)
    if p.status == "draft":
        raise HTTPException(400, "PPW must be submitted before the official document can be generated.")

    context = await _build_document_context(p, db, user)
    html = _render_document_html(context)

    from starlette.concurrency import run_in_threadpool
    from app.utils.pdf import render_ppw_pdf, ChromiumUnavailable, ChromiumRenderFailed
    try:
        pdf_bytes = await run_in_threadpool(render_ppw_pdf, html)
    except ChromiumUnavailable as exc:
        logger.error("PPW document generation unavailable (ppw_id=%s): %s", ppw_id, exc)
        raise HTTPException(503, "PDF generation service is currently unavailable.")
    except ChromiumRenderFailed as exc:
        logger.error("PPW document render failed (ppw_id=%s): %s", ppw_id, exc)
        raise HTTPException(422, "Unable to generate PPW document.")

    roll_or_id = (p.student.student_roll or str(p.student_id)) if p.student else str(p.student_id)
    safe_roll = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in roll_or_id)
    filename = f"PPW-{safe_roll}-{p.status}.pdf"
    encoded_name = urllib.parse.quote(filename, safe="")

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}"},
    )
