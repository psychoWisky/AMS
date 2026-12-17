"""Request & approval tracking across every AMS workflow (BUSINESS_LOGIC.md AR). SAP is out of scope.

Each workflow keeps its own approval rules; this module only READS their stored history and turns every request into
one common shape (`Tracked`): a continuous timeline (submitted -> approvals -> revert with remark -> resubmitted -> …,
never reset), the current holder, steps done / total, and who took part. Workflows whose tables keep only their
current state (Advisory Committee, Course Registration) write `RequestEvent` rows instead (`log_event`).

shortcut: every adapter loads all of its module's non-draft requests and filtering happens in Python — fine for one
university's volume; add per-user SQL pre-filtering if the tracker gets slow.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.comprehensive_exam import (
    ComprehensiveExamApplication, ComprehensiveExamExternalPanelSelection,
    ComprehensiveExamExternalVivaReport, ComprehensiveExamViva, ComprehensiveExamVivaReport,
)
from app.models.course import OfferingFaculty
from app.models.enrollment import CourseRegistration, StudentEnrollment, WithdrawalRequest
from app.models.external_examiner import ExternalExaminerApprovalCycle, ExternalExaminerAssignment, ExternalExaminerSelection
from app.models.faculty_deletion import FacultyDeletionRequest
from app.models.faculty_membership import FacultyMembershipRequest
from app.models.grading import GradeSheet, GradesheetCycle
from app.models.migration import MigrationApplication
from app.models.ppw import Ppw, PpwApprovalCycle, PpwApprovalStage
from app.models.progress_report import ProgressReport, ProgressReportApprovalCycle
from app.models.request_tracking import RequestEvent
from app.models.research import AdvisoryCommittee, CommitteeMember
from app.models.synopsis import Synopsis, SynopsisApprovalCycle
from app.models.thesis import FinalCertificate, Thesis, ThesisApprovalCycle, ThesisExternalEvaluation, ThesisSeminarCertificate

# Role tokens used for stages that belong to a ROLE rather than a named person.
HOD, INCHARGE, DPGS, LIBRARIAN, VC, COE, REGISTRAR, SUPER_ADMIN = "hod", "incharge", "dpgs", "librarian", "vc", "coe", "registrar", "super_admin"
_STAGE_ROLE = {"hod": HOD, "incharge_academic_cell": INCHARGE, "incharge": INCHARGE, "dpgs": DPGS, "dpgs_final": DPGS,
               "librarian": LIBRARIAN, "vc": VC, "coe": COE}
_STAGE_LABEL = {"major_advisor": "Major Advisor", "committee_member": "Advisory Committee member", "hod": "HOD",
                "incharge_academic_cell": "Incharge Academic Cell", "dpgs": "DPGS", "dpgs_final": "DPGS (final approval)",
                "librarian": "Librarian", "vc": "Vice Chancellor", "coe": "Controller of Examinations",
                "creator": "Course Instructor", "instructor": "Co-instructor"}


@dataclass
class Event:
    at: datetime
    action: str                       # submitted / resubmitted / approved / reverted / rejected / completed / …
    label: str                        # the level that acted
    actor_id: Optional[uuid.UUID] = None
    remark: Optional[str] = None


@dataclass
class Tracked:
    module: str
    module_label: str
    id: str
    title: str
    student_id: Optional[uuid.UUID]
    initiator_id: Optional[uuid.UUID]
    state: str                         # in_progress / revised (returned for correction) / approved / rejected / cancelled
    stage_label: Optional[str]         # current level, while in progress
    holder_users: set = field(default_factory=set)
    holder_roles: set = field(default_factory=set)   # role tokens above
    holder_user_roles: set = field(default_factory=set)   # if set, a holder_users match counts only while signed in under one of these roles
    department_id: Optional[uuid.UUID] = None         # for an HOD stage; None = the student's own department
    steps_total: int = 0
    steps_done: int = 0
    resubmitted: bool = False
    events: list = field(default_factory=list)
    participants: set = field(default_factory=set)
    student_href: str = ""
    staff_href: str = ""

    @property
    def updated_at(self) -> Optional[datetime]:
        return max((e.at for e in self.events if e.at), default=None)


def _label(stage) -> str:
    return getattr(stage, "role_label", None) or _STAGE_LABEL.get(stage.stage_type, stage.stage_type.replace("_", " ").title())


def _holder(t: Tracked, stage, user_id) -> None:
    if user_id:
        t.holder_users.add(user_id)
    elif stage.stage_type in _STAGE_ROLE:
        t.holder_roles.add(_STAGE_ROLE[stage.stage_type])


_DONE = ("approved", "deemed_approved")   # gradesheet: an approver who misses the deadline is deemed to approve


def _cycle_family(t: Tracked, cycles, user_of, acted_at_of) -> None:
    """Shared logic for workflows stored as submission rounds (cycles) with one row per approver (stages)."""
    cycles = sorted(cycles, key=lambda c: c.cycle_number)
    for c in cycles:
        t.events.append(Event(c.submitted_at, "submitted" if c.cycle_number == 1 else "resubmitted", "Submitted", t.initiator_id))
        for st in sorted(c.stages, key=lambda s: (acted_at_of(s) or c.submitted_at, s.sequence)):
            t.participants.update(x for x in (user_of(st), getattr(st, "approver_id", None)) if x)
            if st.status in (*_DONE, "reverted") and acted_at_of(st):
                action = "reverted" if st.status == "reverted" else ("deemed approved" if st.status == "deemed_approved" else "approved")
                t.events.append(Event(acted_at_of(st), action, _label(st), getattr(st, "approver_id", None), st.remark))
        finished = getattr(c, "completed_at", None) or getattr(c, "closed_at", None)
        if c.status in ("approved", "completed") and finished:
            t.events.append(Event(finished, "completed", "Fully approved"))
    latest = cycles[-1]
    t.resubmitted = latest.cycle_number > 1
    live = [s for s in latest.stages if s.status != "cancelled"]
    t.steps_total, t.steps_done = len(live), sum(1 for s in live if s.status in _DONE)
    # cycle vocabularies: active/approved/reverted (most workflows), open/completed/reverted (gradesheet)
    t.state = {"approved": "approved", "completed": "approved", "reverted": "revised"}.get(latest.status, "in_progress")
    if t.state == "in_progress":
        pending = sorted((s for s in live if s.status == "pending"), key=lambda s: s.sequence)
        if pending:
            first = pending[0]
            t.stage_label = _label(first)
            for s in pending:
                if s.stage_type == first.stage_type:
                    _holder(t, s, user_of(s))


def _finish(t: Tracked) -> Tracked:
    if t.holder_users and not t.holder_user_roles:
        # A person named as the holder acts under ONE role (the student, or faculty as Major Advisor / committee member / teacher), so the item
        # must not appear under their other roles (an HOD who is also faculty). Callers with another kind of holder set this themselves.
        from app.models.user import UserRole
        t.holder_user_roles = {UserRole.STUDENT} if t.holder_users == {t.student_id} else {UserRole.FACULTY}
    return _finish_rest(t)


def _finish_rest(t: Tracked) -> Tracked:
    t.participants.update(x for x in (t.student_id, t.initiator_id) if x)
    t.participants.update(t.holder_users)
    t.events.sort(key=lambda e: e.at)
    return t


# ── Cycle/stage workflows ────────────────────────────────────────────────────

async def _synopsis(db):
    rows = (await db.execute(select(Synopsis).options(selectinload(Synopsis.cycles).selectinload(SynopsisApprovalCycle.stages)))).scalars().all()
    out = []
    for s in rows:
        if not s.cycles:
            continue
        t = Tracked("synopsis", "Synopsis", str(s.id), s.title or "Synopsis", s.student_id, s.student_id, "", None,
                    student_href="/synopsis", staff_href="/synopsis/approvals")
        _cycle_family(t, s.cycles, lambda st: st.assignee_id, lambda st: st.acted_at)
        out.append(_finish(t))
    return out


async def _thesis(db):
    from app.models.user import UserRole
    rows = (await db.execute(select(Thesis).options(
        selectinload(Thesis.cycles).selectinload(ThesisApprovalCycle.stages),
        selectinload(Thesis.evaluations).selectinload(ThesisExternalEvaluation.assignment).selectinload(ExternalExaminerAssignment.examiner),
    ))).scalars().all()
    out = []
    for th in rows:
        if not th.cycles:
            continue
        kind = "Final Thesis" if th.thesis_type == "final" else "Initial Thesis"
        t = Tracked("thesis", kind, str(th.id), th.title_snapshot or kind, th.student_id, th.student_id, "", None,
                    student_href="/thesis", staff_href="/thesis/approvals")
        _cycle_family(t, th.cycles, lambda st: st.assignee_id, lambda st: st.acted_at)
        for ev in th.evaluations:
            examiner = ev.assignment.examiner.user_id if ev.assignment and ev.assignment.examiner else None
            if examiner:
                t.participants.add(examiner)
            if ev.submitted_at:
                t.events.append(Event(ev.submitted_at, "evaluated", "External Examiner", examiner))
        if th.status == "external_examiner_pending":
            t.stage_label, t.holder_roles = "External Examiner evaluation", set()
            t.holder_users = {ev.assignment.examiner.user_id for ev in th.evaluations
                              if ev.status == "pending" and ev.assignment and ev.assignment.examiner and ev.assignment.examiner.user_id}
            t.holder_user_roles = {UserRole.EXTERNAL_EXAMINER}
        elif th.status == "incharge_final_pending":
            t.stage_label, t.holder_roles = "Final Gradesheet (Incharge Academic Cell)", {INCHARGE}
        out.append(_finish(t))
    return out


async def _ppw(db):
    rows = (await db.execute(select(Ppw).options(
        selectinload(Ppw.approval_cycles).selectinload(PpwApprovalCycle.stages).selectinload(PpwApprovalStage.committee_member)))).scalars().all()
    out = []
    for p in rows:
        if not p.approval_cycles:
            continue
        t = Tracked("ppw", "PPW", str(p.id), p.research_title or "Post Graduate Programme of Work", p.student_id, p.student_id, "", None,
                    student_href="/ppw", staff_href="/ppw/approvals")
        _cycle_family(t, p.approval_cycles, lambda st: st.committee_member.faculty_id if st.committee_member else None, lambda st: st.signed_at)
        out.append(_finish(t))
    return out


async def _progress_report(db):
    rows = (await db.execute(select(ProgressReport).options(selectinload(ProgressReport.cycles).selectinload(ProgressReportApprovalCycle.stages)))).scalars().all()
    out = []
    for r in rows:
        if not r.cycles:
            continue
        t = Tracked("progress_report", "Progress Report", str(r.id), f"Progress Report — semester {r.semester_completed or '—'}",
                    r.student_id, r.student_id, "", None, student_href="/progress-report", staff_href="/progress-report/approvals")
        _cycle_family(t, r.cycles, lambda st: st.assignee_id, lambda st: st.acted_at)
        out.append(_finish(t))
    return out


async def _external_examiner(db):
    rows = (await db.execute(select(ExternalExaminerSelection).options(
        selectinload(ExternalExaminerSelection.cycles).selectinload(ExternalExaminerApprovalCycle.stages)))).scalars().all()
    out = []
    for sel in rows:
        if not sel.cycles:
            continue
        ma = next((st.assignee_id for c in sel.cycles for st in c.stages if st.stage_type == "major_advisor" and st.assignee_id), None)
        t = Tracked("external_examiner", "External Examiner Selection", str(sel.id), "External Examiner Selection", sel.student_id, ma, "", None,
                    staff_href="/external-examiners/approvals")
        _cycle_family(t, sel.cycles, lambda st: st.assignee_id, lambda st: st.acted_at)
        t.participants.discard(sel.student_id)   # the student never sees this module (BUSINESS_LOGIC.md AC.1)
        t.student_id = None
        out.append(_finish(t))
    return out


async def _gradesheet(db):
    from app.models.course import CourseOffering
    rows = (await db.execute(select(GradeSheet).options(
        selectinload(GradeSheet.cycles).selectinload(GradesheetCycle.stages),
        selectinload(GradeSheet.offering).selectinload(CourseOffering.course),
        selectinload(GradeSheet.offering).selectinload(CourseOffering.semester),
    ))).scalars().all()
    out = []
    for g in rows:
        if not g.cycles:
            continue
        off = g.offering
        title = f"Gradesheet — {off.course.course_number} {off.course.title}" if off and off.course else "Gradesheet"
        if off and off.semester:
            title += f" ({off.semester.name})"
        first_submitter = min(g.cycles, key=lambda c: c.cycle_number).submitted_by
        t = Tracked("gradesheet", "Gradesheet", str(g.id), title, None, first_submitter, "", None,
                    department_id=off.department_id if off else None, staff_href="/grading")
        _cycle_family(t, g.cycles, lambda st: st.assigned_user_id, lambda st: st.acted_at)
        out.append(_finish(t))
    return out


async def _ug_batch_review(db):
    """A compiled UG professional-year batch the CoE forwarded, and WHO holds it now: the Incharge Academic Cell (UG) to decide; after "send to moderation" the committee (Professor 1
    proposes, Professor 2 approves, the Dean approves); the CoE to publish (after "return without moderation" or the Dean's approval) or to answer a recall request. Teachers / HODs
    have nothing to act on, so they follow it on the gradesheet's batch panel, not in "Needs your action"."""
    from app.api.v1.endpoints.ug_batch_review import _coe_ids, _incharge_ids
    from app.api.v1.endpoints.ug_moderation import _active_members, _deans
    from app.models.academic import AcademicCalendar
    from app.models.ug import IN_FLIGHT, YEAR_LABELS, UgBatchReview, UgModerationCommittee, UgModerationProposal, UgYearResult
    from app.models.user import College, Program
    from app.core import ug as ugc
    from app.core.student_scope import INCHARGE_SCOPE_ROLES
    from app.models.user import DEAN_ROLES, UserRole
    rows = (await db.execute(select(UgBatchReview, Program, AcademicCalendar, College).join(Program, Program.id == UgBatchReview.program_id)
                             .join(AcademicCalendar, AcademicCalendar.id == UgBatchReview.calendar_id).join(College, College.id == UgBatchReview.college_id))).all()
    out = []
    for r, program, cal, college in rows:
        title = f"UG batch — {program.name} · {YEAR_LABELS[r.professional_year]} · {college.name} ({cal.academic_year})"
        t = Tracked("ug_batch_review", "UG Batch Review", str(r.id), title, None, r.updated_by, "", None, staff_href="/ug-moderation")
        t.events.append(Event(r.created_at, "submitted", "Forwarded by the CoE", r.updated_by))
        batch = ugc.batch_results(r.calendar_id, r.program_id, r.professional_year, r.college_id)
        unpublished = (await db.execute(select(func.count()).select_from(UgYearResult).where(*batch, UgYearResult.status != "published"))).scalar_one()
        label, holders, href, only = None, set(), "/ug-moderation", set()
        if r.state == "with_incharge":
            label, holders, only = "Incharge Academic Cell (UG) to decide", set(await _incharge_ids(db, program)), INCHARGE_SCOPE_ROLES
        elif r.state == "recall_requested":
            label, holders, href, only = "CoE to accept or reject the recall request", set(await _coe_ids(db)), "/ug-results", {UserRole.CONTROLLER_OF_EXAMINATION}
        elif r.state == "cleared":
            if unpublished:
                label, holders, href, only = "CoE to publish (no moderation)", set(await _coe_ids(db)), "/ug-results", {UserRole.CONTROLLER_OF_EXAMINATION}
        else:        # in_moderation
            c = (await db.execute(select(UgModerationCommittee).where(UgModerationCommittee.calendar_id == r.calendar_id, UgModerationCommittee.program_id == r.program_id,
                                                                      UgModerationCommittee.professional_year == r.professional_year,
                                                                      UgModerationCommittee.college_id == r.college_id))).scalar_one_or_none()
            members = await _active_members(db, c.id) if c else {}
            flight = (await db.execute(select(UgModerationProposal).where(UgModerationProposal.committee_id == c.id, UgModerationProposal.status.in_(IN_FLIGHT)))).scalars().first() if c else None
            if c is None or len(members) < 2:
                label, holders, only = "Incharge Academic Cell (UG) to form the moderation committee", set(await _incharge_ids(db, program)), INCHARGE_SCOPE_ROLES
            elif flight is not None and flight.status == "pending_dean":
                label, holders, only = "Dean to approve the moderation", {d.id for d in await _deans(db, r.college_id)}, set(DEAN_ROLES)
            elif flight is not None:
                label, holders = "Moderation Committee — Professor 2 to review", {members[2].faculty_id}
            elif c.status == "moderated":
                if unpublished:
                    label, holders, href, only = "CoE to publish (moderated)", set(await _coe_ids(db)), "/ug-results", {UserRole.CONTROLLER_OF_EXAMINATION}
            else:
                label, holders = "Moderation Committee — Professor 1 to propose", {members[1].faculty_id}
        if label:
            t.state, t.stage_label, t.steps_total, t.steps_done, t.staff_href = "in_progress", label, 3, 1, href
            t.holder_users |= holders
            t.holder_user_roles = set(only)
        else:
            t.state, t.steps_total, t.steps_done = "approved", 3, 3
            t.events.append(Event(r.updated_at, "completed", "Ready to publish / published"))
        out.append(_finish(t))
    return out


# ── Row-per-version workflows (each level's approver/time stored on the row) ──

def _levels(t: Tracked, row, levels, sigs=None, sig_label="Advisory Committee member", before_sigs=1) -> None:
    """`levels`: [(label, at_attr, by_attr_or_id)] in chain order; `sigs` (signature rows) sit after `before_sigs` levels."""
    seq = list(levels)
    for i, (label, at_attr, by) in enumerate(seq):
        if sigs is not None and i == before_sigs:
            for s in sigs:
                t.participants.add(s.faculty_id)
                if s.status == "signed" and s.signed_at:
                    t.events.append(Event(s.signed_at, "approved", s.role_snapshot.replace("_", " ").title() if s.role_snapshot else sig_label, s.faculty_id))
        at = getattr(row, at_attr, None)
        actor = getattr(row, by, None) if isinstance(by, str) else by
        if actor:
            t.participants.add(actor)
        if at:
            t.events.append(Event(at, "approved", label, actor))
    if getattr(row, "reverted_at", None):
        t.events.append(Event(row.reverted_at, "reverted", "Reverted", getattr(row, "reverted_by", None), getattr(row, "revert_remark", None)))
        if getattr(row, "reverted_by", None):
            t.participants.add(row.reverted_by)


def _row_state(t: Tracked, row, holder_map: dict, levels_total: int, done: int) -> None:
    st = row.status
    t.steps_total, t.steps_done = levels_total, done
    if st == "approved":
        t.state = "approved"
    elif st in ("reverted", "unsatisfactory"):
        t.state = "revised"
    else:
        t.state = "in_progress"
        label, holder = holder_map.get(st, (st.replace("_", " ").title(), None))
        t.stage_label = label
        if isinstance(holder, set):
            t.holder_users |= holder
        elif isinstance(holder, uuid.UUID):
            t.holder_users.add(holder)
        elif holder:
            t.holder_roles.add(holder)


def _family(key, rows):
    groups: dict = {}
    for r in rows:
        groups.setdefault(key(r), []).append(r)
    return groups


async def _pg25(db):
    rows = (await db.execute(select(ThesisSeminarCertificate).options(selectinload(ThesisSeminarCertificate.signatures), selectinload(ThesisSeminarCertificate.thesis)))).scalars().all()
    out = []
    for thesis_id, versions in _family(lambda r: r.thesis_id, rows).items():
        versions.sort(key=lambda r: (r.attempt_number, r.version_number))
        student = versions[0].thesis.student_id
        t = Tracked("pg25", "Thesis Seminar Certificate (PG 25)", str(thesis_id), "Thesis Seminar Certificate (PG 25)", student, versions[0].ma_id, "", None,
                    student_href="/thesis", staff_href="/thesis/pg25")
        for i, r in enumerate(versions):
            t.events.append(Event(r.recorded_at, "submitted" if i == 0 else "resubmitted", "Seminar recorded by Major Advisor", r.ma_id))
            if r.status == "unsatisfactory":
                t.events.append(Event(r.recorded_at, "reverted", "Seminar unsatisfactory", r.ma_id))
            _levels(t, r, [("Major Advisor", "ma_signed_at", "ma_id"), ("HOD", "hod_approved_at", "hod_approved_by")], r.signatures)
        last = versions[-1]
        pending = {s.faculty_id for s in last.signatures if s.status == "pending"}
        done = bool(last.ma_signed_at) + sum(s.status == "signed" for s in last.signatures) + bool(last.hod_approved_at)
        _row_state(t, last, {"generated": ("Major Advisor to submit", last.ma_id), "committee_pending": ("Advisory Committee", pending),
                             "hod_pending": ("HOD", HOD)}, 2 + len(last.signatures), done)
        t.resubmitted = len(versions) > 1
        out.append(_finish(t))
    return out


async def _final_certificates(db):
    rows = (await db.execute(select(FinalCertificate).options(selectinload(FinalCertificate.signatures), selectinload(FinalCertificate.thesis)))).scalars().all()
    out = []
    for (thesis_id, kind), versions in _family(lambda r: (r.thesis_id, r.kind), rows).items():
        versions.sort(key=lambda r: (r.attempt_number, r.version_number))
        name = "Form PG-25(A)" if kind == "pg25a" else "Viva Voce Certificate"
        first = versions[0]
        t = Tracked("final_certificate", name, f"{thesis_id}:{kind}", name, first.thesis.student_id, first.generated_by_id, "", None,
                    student_href="/thesis", staff_href="/thesis/final-approvals")
        for i, r in enumerate(versions):
            t.events.append(Event(r.generated_at, "submitted" if i == 0 else "resubmitted", "Generated", r.generated_by_id))
            if r.status == "unsatisfactory":
                t.events.append(Event(r.generated_at, "reverted", "Viva unsatisfactory", r.generated_by_id))
            _levels(t, r, [("Major Advisor", "ma_acted_at", "ma_id"), ("HOD", "hod_approved_at", "hod_approved_by"),
                           ("Incharge Academic Cell", "incharge_approved_at", "incharge_approved_by"), ("DPGS", "dpgs_approved_at", "dpgs_approved_by")], r.signatures)
        last = versions[-1]
        pending = {s.faculty_id for s in last.signatures if s.status == "pending"}
        done = sum(bool(x) for x in (last.ma_acted_at, last.hod_approved_at, last.incharge_approved_at, last.dpgs_approved_at)) + sum(s.status == "signed" for s in last.signatures)
        _row_state(t, last, {"generated": ("Waiting for submission", last.generated_by_id), "ma_pending": ("Major Advisor", last.ma_id),
                             "committee_pending": ("Advisory Committee", pending), "hod_pending": ("HOD", HOD),
                             "incharge_pending": ("Incharge Academic Cell", INCHARGE), "dpgs_pending": ("DPGS", DPGS)},
                   4 + len(last.signatures), done)
        t.resubmitted = len(versions) > 1
        out.append(_finish(t))
    return out


async def _comprehensive(db):
    out = []
    apps = (await db.execute(select(ComprehensiveExamApplication))).scalars().all()
    for a in apps:
        t = Tracked("comprehensive_application", "Comprehensive Exam application", str(a.id), "Comprehensive Examination application",
                    a.student_id, a.student_id, "", None, student_href="/comprehensive-exam", staff_href="/comprehensive-exam")
        t.events.append(Event(a.generated_at, "submitted", "Submitted", a.student_id))
        _levels(t, a, [("Major Advisor", "ma_acted_at", "ma_id"), ("HOD", "hod_approved_at", "hod_approved_by"),
                       ("Incharge Academic Cell", "incharge_approved_at", "incharge_approved_by"), ("DPGS", "dpgs_approved_at", "dpgs_approved_by")])
        done = sum(bool(x) for x in (a.ma_acted_at, a.hod_approved_at, a.incharge_approved_at, a.dpgs_approved_at))
        _row_state(t, a, {"generated": ("Waiting for submission", a.student_id), "ma_pending": ("Major Advisor", a.ma_id), "hod_pending": ("HOD", HOD),
                          "incharge_pending": ("Incharge Academic Cell", INCHARGE), "dpgs_pending": ("DPGS", DPGS)}, 4, done)
        out.append(_finish(t))

    reports = (await db.execute(select(ComprehensiveExamVivaReport).options(
        selectinload(ComprehensiveExamVivaReport.signatures),
        selectinload(ComprehensiveExamVivaReport.viva).selectinload(ComprehensiveExamViva.application)))).scalars().all()
    for app_id, versions in _family(lambda r: r.viva.application_id, reports).items():
        versions.sort(key=lambda r: (r.viva.attempt_number, r.version_number))
        student = versions[0].viva.application.student_id
        t = Tracked("comprehensive_viva_report", "Comprehensive Exam — Internal Viva Report", str(app_id), "Internal Viva Report",
                    student, versions[0].generated_by_id, "", None, student_href="/comprehensive-exam", staff_href="/comprehensive-exam")
        for i, r in enumerate(versions):
            t.events.append(Event(r.generated_at, "submitted" if i == 0 else "resubmitted", "Generated by Major Advisor", r.generated_by_id))
            _levels(t, r, [("Major Advisor", "ma_acted_at", r.generated_by_id), ("HOD", "hod_approved_at", "hod_approved_by"),
                           ("Incharge Academic Cell", "incharge_approved_at", "incharge_approved_by"), ("DPGS", "dpgs_approved_at", "dpgs_approved_by")], r.signatures)
        last = versions[-1]
        pending = {s.faculty_id for s in last.signatures if s.status == "pending"}
        done = sum(bool(x) for x in (last.ma_acted_at, last.hod_approved_at, last.incharge_approved_at, last.dpgs_approved_at)) + sum(s.status == "signed" for s in last.signatures)
        _row_state(t, last, {"generated": ("Major Advisor to submit", last.generated_by_id), "ma_pending": ("Major Advisor", last.generated_by_id),
                             "committee_pending": ("Advisory Committee", pending), "hod_pending": ("HOD", HOD),
                             "incharge_pending": ("Incharge Academic Cell", INCHARGE), "dpgs_pending": ("DPGS", DPGS)}, 4 + len(last.signatures), done)
        t.resubmitted = len(versions) > 1
        out.append(_finish(t))

    ext = (await db.execute(select(ComprehensiveExamExternalVivaReport).options(
        selectinload(ComprehensiveExamExternalVivaReport.signatures), selectinload(ComprehensiveExamExternalVivaReport.application)))).scalars().all()
    for app_id, versions in _family(lambda r: r.application_id, ext).items():
        versions.sort(key=lambda r: r.version_number)
        t = Tracked("comprehensive_external_report", "Comprehensive Exam — External Viva Report", str(app_id), "External Viva Report",
                    versions[0].application.student_id, versions[0].uploaded_by, "", None, student_href="/comprehensive-exam", staff_href="/comprehensive-exam")
        for i, r in enumerate(versions):
            t.events.append(Event(r.submitted_at or r.uploaded_at, "submitted" if i == 0 else "resubmitted", "Uploaded by Major Advisor", r.uploaded_by))
            _levels(t, r, [("HOD", "hod_approved_at", "hod_approved_by"), ("Incharge Academic Cell", "incharge_approved_at", "incharge_approved_by"),
                           ("DPGS", "dpgs_approved_at", "dpgs_approved_by")], r.signatures, before_sigs=0)
        last = versions[-1]
        pending = {s.faculty_id for s in last.signatures if s.status == "pending"}
        done = sum(bool(x) for x in (last.hod_approved_at, last.incharge_approved_at, last.dpgs_approved_at)) + sum(s.status == "signed" for s in last.signatures)
        _row_state(t, last, {"uploaded": ("Major Advisor to submit", last.uploaded_by), "committee_pending": ("Advisory Committee", pending),
                             "hod_pending": ("HOD", HOD), "incharge_pending": ("Incharge Academic Cell", INCHARGE), "dpgs_pending": ("DPGS", DPGS)},
                   3 + len(last.signatures), done)
        t.resubmitted = len(versions) > 1
        out.append(_finish(t))

    sels = (await db.execute(select(ComprehensiveExamExternalPanelSelection).options(
        selectinload(ComprehensiveExamExternalPanelSelection.cycles), selectinload(ComprehensiveExamExternalPanelSelection.application)))).scalars().all()
    for sel in sels:
        if not sel.cycles:
            continue
        cycles = sorted(sel.cycles, key=lambda c: c.cycle_number)
        t = Tracked("comprehensive_external_panel", "Comprehensive Exam — External Panel", str(sel.id), "PhD External Panel",
                    sel.application.student_id if sel.application else None, cycles[0].ma_id, "", None, staff_href="/comprehensive-exam")
        for c in cycles:
            t.events.append(Event(c.submitted_at, "submitted" if c.cycle_number == 1 else "resubmitted", "Proposed by Major Advisor", c.ma_id))
            _levels(t, c, [("HOD", "hod_approved_at", "hod_approved_by"), ("Incharge Academic Cell", "incharge_approved_at", "incharge_approved_by"),
                           ("DPGS", "dpgs_approved_at", "dpgs_approved_by"), ("Vice Chancellor (selection)", "vc_selection_completed_at", None)])
        last = cycles[-1]
        t.resubmitted = len(cycles) > 1
        done = sum(bool(x) for x in (last.hod_approved_at, last.incharge_approved_at, last.dpgs_approved_at, last.vc_selection_completed_at))
        t.steps_total, t.steps_done = 4, done
        t.state = {"approved": "approved", "reverted": "revised"}.get(last.status, "in_progress")
        if t.state == "in_progress":
            label, role = [("HOD", HOD), ("Incharge Academic Cell", INCHARGE), ("DPGS", DPGS), ("Vice Chancellor", VC)][min(done, 3)]
            t.stage_label = label
            t.holder_roles.add(role)
        t.participants.discard(t.student_id)
        t.student_id = None                       # the student never sees panel selection
        out.append(_finish(t))
    return out


# ── Single-decision workflows ────────────────────────────────────────────────

def _decision(t: Tracked, submitted_at, submitter, status, decided_at, decided_by, remark, label, *, pending="submitted", holder=None) -> None:
    if submitted_at:
        t.events.append(Event(submitted_at, "submitted", "Submitted", submitter))
    t.steps_total = 1
    if status == pending:
        t.state, t.stage_label = "in_progress", label
        if isinstance(holder, set):
            t.holder_users |= holder
        elif holder:
            t.holder_roles.add(holder)
    elif status in ("approved", "rejected", "cancelled"):
        t.state, t.steps_done = status, int(status != "cancelled")
        if decided_at:
            t.events.append(Event(decided_at, status, label if status != "cancelled" else "Cancelled by requester", decided_by, remark))
        if decided_by:
            t.participants.add(decided_by)


async def _migration(db):
    out = []
    for m in (await db.execute(select(MigrationApplication).where(MigrationApplication.status != "draft"))).scalars().all():
        t = Tracked("migration", "Migration", str(m.id), "Migration application", m.student_id, m.student_id, "", None,
                    student_href="/migration", staff_href="/migration/approvals")
        _decision(t, m.submitted_at, m.student_id, m.status, m.decided_at, m.decided_by, m.decision_remark, "Registrar", holder=REGISTRAR)
        out.append(_finish(t))
    return out


async def _withdrawals(db):
    from app.models.course import CourseOffering
    rows = (await db.execute(select(WithdrawalRequest).options(
        selectinload(WithdrawalRequest.enrollment).selectinload(StudentEnrollment.offering).selectinload(CourseOffering.course)))).scalars().all()
    teachers: dict = {}
    for oid, fid in (await db.execute(select(OfferingFaculty.offering_id, OfferingFaculty.faculty_id))).all():
        teachers.setdefault(oid, set()).add(fid)
    out = []
    for w in rows:
        e = w.enrollment
        course = e.offering.course if e and e.offering else None
        who = set(teachers.get(e.offering_id, set())) | ({e.instructor_id} if e and e.instructor_id else set())
        t = Tracked("withdrawal", "Course Withdrawal", str(w.id), f"Withdraw from {course.course_number} {course.title}" if course else "Course withdrawal",
                    e.student_id if e else None, w.requested_by, "", None, student_href="/course-registration", staff_href="/course-request")
        _decision(t, w.requested_at, w.requested_by, w.status, w.decided_at, w.decided_by, w.decision_remark, "Course Teacher", pending="pending", holder=who)
        t.participants |= who
        out.append(_finish(t))
    return out


async def _faculty_requests(db):
    out = []
    for r in (await db.execute(select(FacultyDeletionRequest))).scalars().all():
        t = Tracked("faculty_deletion", "Faculty removal request", str(r.id), f"Remove {r.faculty_name_snapshot}", None, r.requested_by, "", None,
                    department_id=r.department_id, staff_href="/faculties")
        _decision(t, r.created_at, r.requested_by, r.status, r.decided_at, r.decided_by, r.decision_remark, "Super Admin", pending="pending", holder=SUPER_ADMIN)
        out.append(_finish(t))
    for r in (await db.execute(select(FacultyMembershipRequest).options(selectinload(FacultyMembershipRequest.faculty)))).scalars().all():
        name = r.faculty.full_name if r.faculty else "faculty member"
        t = Tracked("faculty_membership", "Faculty membership request", str(r.id), f"{'Add' if r.kind == 'add' else 'Remove'} {name}", None, r.requested_by,
                    "", None, department_id=r.department_id, staff_href="/faculties")
        _decision(t, r.created_at, r.requested_by, r.status, r.decided_at, r.decided_by, r.decision_remark, "Super Admin", pending="pending", holder=SUPER_ADMIN)
        t.participants.add(r.faculty_id)
        out.append(_finish(t))
    return out


# ── Event-logged workflows (no per-step history in their own tables) ────────

def log_event(db: AsyncSession, module: str, request_id, action: str, actor=None, stage_label: Optional[str] = None, remark: Optional[str] = None) -> None:
    """Append one approval action to the audit log. Called by workflows without their own step history. Does not commit."""
    db.add(RequestEvent(module=module, request_id=str(request_id), action=action, stage_label=stage_label,
                        actor_id=getattr(actor, "id", None), actor_role=getattr(getattr(actor, "active_role", None), "value", None), remark=remark))


_COMMITTEE_STAGES = {  # status -> (label, holder, steps done)
    "major_advisor_pending": ("Major Advisor to accept", "ma", 0), "member_selection": ("Major Advisor to select members", "ma", 1),
    "members_pending": ("Committee members to accept", "members", 1), "hod_pending": ("HOD", HOD, 2),
    "incharge_pending": ("Incharge Academic Cell", INCHARGE, 3), "dpgs_pending": ("DPGS", DPGS, 4),
}
_REGISTRATION_STAGES = {
    "teacher_pending": ("Course Teachers", "teachers", 0), "card_pending": ("Student to submit registration card", "student", 1),
    "major_advisor_pending": ("Major Advisor", "ma", 2), "hod_pending": ("HOD", HOD, 3),
    "incharge_pending": ("Incharge Academic Cell", INCHARGE, 4), "dpgs_pending": ("DPGS", DPGS, 5),
}


async def _logged(db):
    events: dict = {}
    for ev in (await db.execute(select(RequestEvent).order_by(RequestEvent.created_at))).scalars().all():
        events.setdefault((ev.module, ev.request_id), []).append(Event(ev.created_at, ev.action, ev.stage_label or "", ev.actor_id, ev.remark))
    committees = (await db.execute(select(AdvisoryCommittee).options(selectinload(AdvisoryCommittee.members)))).scalars().all()
    out = []
    for c in committees:
        ma = next((m.faculty_id for m in c.members if m.role == "major_advisor"), None)
        t = Tracked("advisory_committee", "Advisory Committee", str(c.id), c.research_title or "Advisory Committee", c.student_id, ma, "", None,
                    student_href="/research", staff_href="/research")
        t.events = list(events.get(("advisory_committee", str(c.id)), []))
        t.participants.update(m.faculty_id for m in c.members if m.faculty_id)
        t.participants.update(e.actor_id for e in t.events if e.actor_id)
        t.steps_total = 5
        if c.status in ("dpgs_approved", "hod_approved"):
            t.state, t.steps_done = "approved", 5
        elif c.status == "reverted":
            t.state = "revised"
        else:
            label, holder, done = _COMMITTEE_STAGES.get(c.status, (c.status.replace("_", " ").title(), None, 0))
            t.state, t.stage_label, t.steps_done = "in_progress", label, done
            if holder == "ma" and ma:
                t.holder_users.add(ma)
            elif holder == "members":
                t.holder_users |= {m.faculty_id for m in c.members if m.faculty_id and m.accepted is None and m.role != "major_advisor"}
            elif holder:
                t.holder_roles.add(holder)
        t.resubmitted = any(e.action in ("resubmitted", "reverted") for e in t.events)
        out.append(_finish(t))

    regs = (await db.execute(select(CourseRegistration).options(selectinload(CourseRegistration.items).selectinload(StudentEnrollment.offering)))).scalars().all()
    teachers: dict = {}
    for oid, fid in (await db.execute(select(OfferingFaculty.offering_id, OfferingFaculty.faculty_id))).all():
        teachers.setdefault(oid, set()).add(fid)
    ma_rows = (await db.execute(
        select(AdvisoryCommittee.student_id, CommitteeMember.faculty_id).join(CommitteeMember, CommitteeMember.committee_id == AdvisoryCommittee.id)
        .where(CommitteeMember.role == "major_advisor"))).all()
    ma_of = {sid: fid for sid, fid in ma_rows}
    for r in regs:
        t = Tracked("course_registration", "Course Registration", str(r.id), "Course Registration", r.student_id, r.student_id, "", None,
                    student_href="/course-registration", staff_href="/course-request")
        t.events = [Event(r.submitted_at, "submitted", "Submitted", r.student_id)] + list(events.get(("course_registration", str(r.id)), []))
        if r.dpgs_approved_at and not any(e.label == "DPGS" for e in t.events):
            t.events.append(Event(r.dpgs_approved_at, "approved", "DPGS", r.dpgs_approved_by))
        item_teachers = set()
        for e in r.items:
            item_teachers |= teachers.get(e.offering_id, set())
            if e.instructor_id:
                item_teachers.add(e.instructor_id)
        t.participants |= item_teachers | {e.actor_id for e in t.events if e.actor_id}
        if ma_of.get(r.student_id):
            t.participants.add(ma_of[r.student_id])
        t.steps_total = 6
        if r.stage == "dpgs_approved":
            t.state, t.steps_done = "approved", 6
        else:
            label, holder, done = _REGISTRATION_STAGES.get(r.stage, (r.stage.replace("_", " ").title(), None, 0))
            t.state, t.stage_label, t.steps_done = ("revised" if r.reverted_at and r.stage == "teacher_pending" and r.revert_remark else "in_progress"), label, done
            if holder == "teachers":
                t.holder_users |= {fid for e in r.items if e.status == "pending" for fid in (teachers.get(e.offering_id, set()) | ({e.instructor_id} if e.instructor_id else set()))}
            elif holder == "student":
                t.holder_users.add(r.student_id)
            elif holder == "ma" and ma_of.get(r.student_id):
                t.holder_users.add(ma_of[r.student_id])
            elif holder:
                t.holder_roles.add(holder)
        t.resubmitted = bool(r.reverted_at)
        out.append(_finish(t))
    return out


_REVISION_LABEL = {"synopsis": "Synopsis", "ppw": "PPW", "advisory_committee": "Advisory Committee"}


def _revision_initiator_roles(initiator_role) -> set:
    """The item belongs to the role the initiator acted under, so a person who is also (say) Faculty and HOD sees an HOD-initiated revision only as HOD."""
    from app.models.user import UserRole
    return {"student": {UserRole.STUDENT}, "hod": {UserRole.HOD}}.get(initiator_role, {UserRole.FACULTY})  # major advisor


async def _revisions(db):
    """Post-approval revisions (BUSINESS_LOGIC.md AS): proceeding approval MA -> HOD -> Incharge, then changes, then
    the original chain (tracked by the original workflow's own row)."""
    from app.models.revision import RevisionRequest
    events: dict = {}
    for ev in (await db.execute(select(RequestEvent).where(RequestEvent.module == "revision").order_by(RequestEvent.created_at))).scalars().all():
        events.setdefault(ev.request_id, []).append(Event(ev.created_at, ev.action, ev.stage_label or "", ev.actor_id, ev.remark))
    ma_of = dict((await db.execute(
        select(AdvisoryCommittee.student_id, CommitteeMember.faculty_id).join(CommitteeMember, CommitteeMember.committee_id == AdvisoryCommittee.id)
        .where(CommitteeMember.role == "major_advisor", CommitteeMember.accepted == True))).all())  # noqa: E712
    out = []
    for r in (await db.execute(select(RevisionRequest))).scalars().all():
        t = Tracked("revision", "Revised Request", str(r.id), f"{_REVISION_LABEL[r.module]} — Revision {r.revision_number}", r.student_id,
                    r.initiated_by, "", None, student_href="/revisions", staff_href="/revisions")
        t.events = list(events.get(str(r.id), []))
        t.participants.update(x for x in (r.ma_approved_by, r.hod_approved_by, r.incharge_approved_by, r.reverted_by, ma_of.get(r.student_id)) if x)
        t.steps_total = 3 - (1 if r.initiator_role in ("major_advisor", "hod") else 0)
        t.steps_done = sum(1 for x in (r.ma_approved_at, r.hod_approved_at, r.incharge_approved_at) if x)
        t.resubmitted = any(e.action == "reverted" for e in t.events)
        t.state = {"approved": "approved", "cancelled": "cancelled", "reverted": "revised"}.get(r.status, "in_progress")
        if r.status == "ma_pending":
            t.stage_label = "Major Advisor (proceeding)"
            if ma_of.get(r.student_id):
                t.holder_users.add(ma_of[r.student_id])
        elif r.status == "hod_pending":
            t.stage_label = "HOD (proceeding)"; t.holder_roles.add(HOD)
        elif r.status == "incharge_pending":
            t.stage_label = "Incharge Academic Cell (proceeding)"; t.holder_roles.add(INCHARGE)
        elif r.status == "editing":
            t.stage_label = "Changes in progress"
            t.holder_users.add(r.student_id if r.initiator_role == "student" else r.initiated_by)
            t.holder_user_roles = _revision_initiator_roles(r.initiator_role)
        elif r.status == "resubmitted":
            t.stage_label = f"Revised {_REVISION_LABEL[r.module]} under re-approval"
        elif r.status == "reverted" and r.initiated_by:
            t.holder_users.add(r.initiated_by)
            t.holder_user_roles = _revision_initiator_roles(r.initiator_role)
        out.append(_finish(t))
    return out


ADAPTERS = (_synopsis, _thesis, _ppw, _progress_report, _external_examiner, _gradesheet, _ug_batch_review, _pg25, _final_certificates,
            _comprehensive, _migration, _withdrawals, _faculty_requests, _logged, _revisions)


async def all_requests(db: AsyncSession) -> list[Tracked]:
    out: list[Tracked] = []
    for adapter in ADAPTERS:
        out.extend(await adapter(db))
    return out
