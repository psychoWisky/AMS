"""Post-approval revisions of Synopsis / PPW / Advisory Committee (BUSINESS_LOGIC.md AS) — shared helpers used by the
revisions endpoints and by the three workflows' own submit / final-approval / committee-edit code paths."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.request_tracker import log_event
from app.models.revision import OPEN_REVISION_STATUSES, RevisionRequest

STEP_ORDER = ("ma_pending", "hod_pending", "incharge_pending")
_SKIP_FOR = {"major_advisor": "ma_pending", "hod": "hod_pending"}   # the starter's own step counts as done
STATUS_LABEL = {"ma_pending": "Proceeding — Major Advisor approval pending", "hod_pending": "Proceeding — HOD approval pending",
                "incharge_pending": "Proceeding — Incharge Academic Cell approval pending", "reverted": "Proceeding returned for correction",
                "editing": "Proceeding approved — changes in progress", "resubmitted": "Revised version under re-approval",
                "approved": "Revision approved", "cancelled": "Cancelled"}
STEP_LABEL = {"ma_pending": "Major Advisor", "hod_pending": "HOD", "incharge_pending": "Incharge Academic Cell"}


def first_step(initiator_role: str) -> str:
    return next(s for s in STEP_ORDER if s != _SKIP_FOR.get(initiator_role))


def next_step(current: str, initiator_role: str) -> Optional[str]:
    """The step after `current`, skipping the starter's own; None once the Incharge has approved."""
    later = STEP_ORDER[STEP_ORDER.index(current) + 1:]
    return next((s for s in later if s != _SKIP_FOR.get(initiator_role)), None)


async def open_revision(db: AsyncSession, module: str, target_id: UUID) -> Optional[RevisionRequest]:
    """The open revision of a target (Synopsis: matched on the approved row OR the revised row)."""
    return (await db.execute(select(RevisionRequest).where(
        RevisionRequest.module == module, RevisionRequest.status.in_(OPEN_REVISION_STATUSES),
        or_(RevisionRequest.target_id == target_id, RevisionRequest.new_target_id == target_id),
    ).with_for_update())).scalar_one_or_none()


async def next_revision_number(db: AsyncSession, module: str, student_id: UUID) -> int:
    return ((await db.execute(select(func.max(RevisionRequest.revision_number)).where(
        RevisionRequest.module == module, RevisionRequest.student_id == student_id))).scalar_one() or 0) + 1


async def require_editing(db: AsyncSession, module: str, target_id: UUID, what: str) -> RevisionRequest:
    rev = await open_revision(db, module, target_id)
    if not rev or rev.status != "editing":
        raise HTTPException(409, f"This {what} is approved. Changes need an approved revision request (proceeding PDF approved by "
                                 "Major Advisor, HOD and Incharge Academic Cell) first.")
    return rev


async def mark_resubmitted(db: AsyncSession, module: str, target_id: UUID, actor=None) -> None:
    """The revised version entered its original approval chain."""
    rev = await open_revision(db, module, target_id)
    if rev and rev.status == "editing":
        rev.status = "resubmitted"
        log_event(db, "revision", rev.id, "resubmitted", actor, "Revised version submitted for re-approval")


async def mark_completed(db: AsyncSession, module: str, target_id: UUID, actor=None) -> None:
    """The original chain approved the revised version."""
    rev = await open_revision(db, module, target_id)
    if rev and rev.status in ("editing", "resubmitted"):
        rev.status, rev.completed_at = "approved", datetime.now(timezone.utc)
        log_event(db, "revision", rev.id, "completed", actor, "Revised version fully approved")


async def pending_work_for_student(db: AsyncSession, faculty_id: UUID, student_id: UUID) -> list[str]:
    """Work a committee member still has to do for THIS student (BUSINESS_LOGIC.md AS.6): pending approval stages or
    signatures. A member with any of these cannot be removed or replaced."""
    from app.models.comprehensive_exam import (ComprehensiveExamApplication, ComprehensiveExamExternalReportSignature,
                                               ComprehensiveExamExternalVivaReport, ComprehensiveExamViva,
                                               ComprehensiveExamVivaReport, ComprehensiveExamVivaReportSignature)
    from app.models.external_examiner import ExternalExaminerApprovalCycle, ExternalExaminerApprovalStage, ExternalExaminerSelection
    from app.models.ppw import Ppw, PpwApprovalCycle, PpwApprovalStage
    from app.models.progress_report import ProgressReport, ProgressReportApprovalCycle, ProgressReportApprovalStage
    from app.models.research import CommitteeMember
    from app.models.synopsis import Synopsis, SynopsisApprovalCycle, SynopsisApprovalStage
    from app.models.thesis import (FinalCertificate, FinalCertificateSignature, Thesis, ThesisApprovalCycle, ThesisApprovalStage,
                                   ThesisSeminarCertificate, ThesisSeminarCertificateSignature)

    async def n(q) -> int:
        return (await db.execute(q)).scalar_one()

    out = []
    for label, stage, cycle, parent, fk in (
        ("Synopsis", SynopsisApprovalStage, SynopsisApprovalCycle, Synopsis, SynopsisApprovalCycle.synopsis_id),
        ("Thesis", ThesisApprovalStage, ThesisApprovalCycle, Thesis, ThesisApprovalCycle.thesis_id),
        ("Progress Report", ProgressReportApprovalStage, ProgressReportApprovalCycle, ProgressReport, ProgressReportApprovalCycle.report_id),
        ("External Examiner Selection", ExternalExaminerApprovalStage, ExternalExaminerApprovalCycle, ExternalExaminerSelection, ExternalExaminerApprovalCycle.selection_id),
    ):
        if await n(select(func.count()).select_from(stage).join(cycle, cycle.id == stage.cycle_id).join(parent, parent.id == fk)
                   .where(stage.assignee_id == faculty_id, stage.status == "pending", parent.student_id == student_id)):
            out.append(f"pending {label} approval")
    if await n(select(func.count()).select_from(PpwApprovalStage).join(PpwApprovalCycle, PpwApprovalCycle.id == PpwApprovalStage.cycle_id)
               .join(Ppw, Ppw.id == PpwApprovalCycle.ppw_id).join(CommitteeMember, CommitteeMember.id == PpwApprovalStage.committee_member_id)
               .where(CommitteeMember.faculty_id == faculty_id, PpwApprovalStage.status == "pending", Ppw.student_id == student_id)):
        out.append("pending PPW approval")
    for label, sig, cert, link in (
        ("PG25 signature", ThesisSeminarCertificateSignature, ThesisSeminarCertificate, ThesisSeminarCertificate.thesis_id),
        ("PG-25(A)/Viva signature", FinalCertificateSignature, FinalCertificate, FinalCertificate.thesis_id),
    ):
        if await n(select(func.count()).select_from(sig).join(cert, cert.id == sig.certificate_id).join(Thesis, Thesis.id == link)
                   .where(sig.faculty_id == faculty_id, sig.status == "pending", Thesis.student_id == student_id)):
            out.append(f"pending {label}")
    if await n(select(func.count()).select_from(ComprehensiveExamVivaReportSignature)
               .join(ComprehensiveExamVivaReport, ComprehensiveExamVivaReport.id == ComprehensiveExamVivaReportSignature.report_id)
               .join(ComprehensiveExamViva, ComprehensiveExamViva.id == ComprehensiveExamVivaReport.viva_id)
               .join(ComprehensiveExamApplication, ComprehensiveExamApplication.id == ComprehensiveExamViva.application_id)
               .where(ComprehensiveExamVivaReportSignature.faculty_id == faculty_id, ComprehensiveExamVivaReportSignature.status == "pending",
                      ComprehensiveExamApplication.student_id == student_id)):
        out.append("pending Comprehensive Exam viva report signature")
    if await n(select(func.count()).select_from(ComprehensiveExamExternalReportSignature)
               .join(ComprehensiveExamExternalVivaReport, ComprehensiveExamExternalVivaReport.id == ComprehensiveExamExternalReportSignature.report_id)
               .join(ComprehensiveExamApplication, ComprehensiveExamApplication.id == ComprehensiveExamExternalVivaReport.application_id)
               .where(ComprehensiveExamExternalReportSignature.faculty_id == faculty_id, ComprehensiveExamExternalReportSignature.status == "pending",
                      ComprehensiveExamApplication.student_id == student_id)):
        out.append("pending Comprehensive Exam external report signature")
    return out
