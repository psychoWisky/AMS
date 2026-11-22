"""Clearance workflow: AVFU's prescribed form (a versioned FILE template) -> student upload -> SAP administrator review.

Every uploaded version and every review is preserved (immutable/append-only in the database). Statuses of a case:
  not_submitted -> submitted -> approved | returned_for_correction;  returned_for_correction -> resubmitted -> approved | returned…
  approved -> returned_for_correction when a SAP administrator REOPENS it (remark mandatory; the approved submission and its approval
  stay in history, and the student must upload a new version that is reviewed again).
Only a SAP administrator can approve, return or reopen; a student can upload only while the case is `not_submitted` or
`returned_for_correction`, so an approved document can never be silently replaced.
`is_approved` re-derives the answer from the append-only history (never from the cached status) and is what payment initiation,
evidence submission and admission confirmation rely on."""
from typing import Optional

from fastapi import HTTPException, UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.sap import documents
from app.core.sap.common import need_remark, now
from app.core.sap.sap_audit import audit
from app.models.sap import (
    ADMISSION_TERMINAL, ClearanceCase, ClearanceFormTemplate, ClearanceReview, ClearanceSubmission, SapFile, SemesterAdmission,
)

_UPLOADABLE = ("not_submitted", "returned_for_correction")
_REVIEWABLE = ("submitted", "resubmitted")


async def resolve_template(db: AsyncSession, window_id) -> Optional[ClearanceFormTemplate]:
    """The window's active template, else the global default (if any)."""
    for wid in (window_id, None):
        q = select(ClearanceFormTemplate).where(ClearanceFormTemplate.is_active.is_(True))
        q = q.where(ClearanceFormTemplate.window_id == wid) if wid is not None else q.where(ClearanceFormTemplate.window_id.is_(None))
        t = (await db.execute(q)).scalar_one_or_none()
        if t:
            return t
    return None


async def publish_template(db: AsyncSession, actor, window_id, upload: UploadFile, note: Optional[str]) -> ClearanceFormTemplate:
    data, sha = await documents.read_validated_pdf(upload)
    q = select(func.max(ClearanceFormTemplate.version))
    q = q.where(ClearanceFormTemplate.window_id == window_id) if window_id is not None else q.where(ClearanceFormTemplate.window_id.is_(None))
    version = ((await db.execute(q)).scalar_one() or 0) + 1
    old = (await db.execute(
        (select(ClearanceFormTemplate).where(ClearanceFormTemplate.is_active.is_(True), ClearanceFormTemplate.window_id == window_id) if window_id is not None
         else select(ClearanceFormTemplate).where(ClearanceFormTemplate.is_active.is_(True), ClearanceFormTemplate.window_id.is_(None))).with_for_update()
    )).scalar_one_or_none()
    if old:
        old.is_active = False
        await db.flush()
    f = documents.create_file(db, data=data, sha256=sha, original_filename=upload.filename, kind="clearance_template", owner_student_id=None, uploaded_by=actor.id)
    await db.flush()
    t = ClearanceFormTemplate(window_id=window_id, version=version, file_id=f.id, is_active=True, note=(note or None), published_by=actor.id)
    db.add(t)
    await db.flush()
    audit(db, actor, "clearance_template.publish", "clearance_template", t.id, new={"window_id": window_id, "version": version, "file_id": f.id, "sha256": sha})
    return t


async def case_for_admission(db: AsyncSession, admission_id, *, lock: bool = False) -> ClearanceCase:
    q = select(ClearanceCase).where(ClearanceCase.admission_id == admission_id)
    if lock:
        q = q.with_for_update()
    c = (await db.execute(q)).scalar_one_or_none()
    if not c:
        raise HTTPException(404, "Clearance case not found.")
    return c


async def submissions(db: AsyncSession, case_id) -> list[tuple[ClearanceSubmission, SapFile, list[ClearanceReview]]]:
    """Full history, oldest first: each version with its file metadata and its reviews (oldest first)."""
    subs = (await db.execute(
        select(ClearanceSubmission, SapFile).join(SapFile, SapFile.id == ClearanceSubmission.file_id)
        .where(ClearanceSubmission.case_id == case_id).order_by(ClearanceSubmission.version_no)
    )).all()
    out = []
    for s, f in subs:
        revs = list((await db.execute(select(ClearanceReview).where(ClearanceReview.submission_id == s.id).order_by(ClearanceReview.seq))).scalars().all())
        out.append((s, f, revs))
    return out


async def is_approved(db: AsyncSession, admission_id) -> bool:
    """True only if the LATEST submission's LATEST review is an approval (derived from history, not from the cached case status)."""
    case = (await db.execute(select(ClearanceCase.id).where(ClearanceCase.admission_id == admission_id))).scalar_one_or_none()
    if case is None:
        return False
    latest = (await db.execute(
        select(ClearanceSubmission.id).where(ClearanceSubmission.case_id == case).order_by(ClearanceSubmission.version_no.desc()).limit(1)
    )).scalar_one_or_none()
    if latest is None:
        return False
    decision = (await db.execute(
        select(ClearanceReview.decision).where(ClearanceReview.submission_id == latest).order_by(ClearanceReview.seq.desc()).limit(1)
    )).scalar_one_or_none()
    return decision == "approved"


async def _admission(db: AsyncSession, admission_id, *, lock: bool = False) -> SemesterAdmission:
    q = select(SemesterAdmission).where(SemesterAdmission.id == admission_id)
    if lock:
        q = q.with_for_update()
    a = (await db.execute(q)).scalar_one_or_none()
    if not a:
        raise HTTPException(404, "Admission not found.")
    return a


async def submit(db: AsyncSession, student, admission_id, upload: UploadFile, note: Optional[str]) -> ClearanceSubmission:
    """A student uploads a (corrected) clearance form. Ownership is enforced by the caller loading the admission for THIS student."""
    adm = await _admission(db, admission_id)
    if adm.student_id != student.id:
        raise HTTPException(404, "Admission not found.")
    if adm.status in ADMISSION_TERMINAL:
        raise HTTPException(409, "This admission is closed.")
    case = await case_for_admission(db, adm.id, lock=True)
    if case.status == "approved":
        raise HTTPException(409, "Your clearance is approved. Only a SAP administrator can reopen it.")
    if case.status not in _UPLOADABLE:
        raise HTTPException(409, "Your clearance form is awaiting review.")
    data, sha = await documents.read_validated_pdf(upload)
    version = ((await db.execute(select(func.max(ClearanceSubmission.version_no)).where(ClearanceSubmission.case_id == case.id))).scalar_one() or 0) + 1
    f = documents.create_file(db, data=data, sha256=sha, original_filename=upload.filename, kind="clearance_submission", owner_student_id=student.id, uploaded_by=student.id)
    await db.flush()
    sub = ClearanceSubmission(case_id=case.id, version_no=version, file_id=f.id, student_note=((note or "").strip() or None), submitted_by=student.id)
    db.add(sub)
    case.status = "submitted" if version == 1 else "resubmitted"
    await db.flush()
    audit(db, student, "clearance.submit", "clearance_submission", sub.id, new={"admission_id": adm.id, "version": version, "file_id": f.id, "sha256": sha}, actor_kind="STUDENT")
    return sub


async def review(db: AsyncSession, admin, case_id, decision: str, remark: Optional[str]) -> ClearanceCase:
    """Approve or return the pending (latest) submission. A return needs a non-blank remark."""
    from app.core.sap import admission as adm_svc
    from app.core.sap import obligations
    if decision not in ("approved", "returned"):
        raise HTTPException(422, "Decision must be 'approved' or 'returned'.")
    if decision == "returned":
        remark = need_remark(remark, "A correction remark")
    case = (await db.execute(select(ClearanceCase).where(ClearanceCase.id == case_id).with_for_update())).scalar_one_or_none()
    if not case:
        raise HTTPException(404, "Clearance case not found.")
    if case.status not in _REVIEWABLE:
        raise HTTPException(409, "There is no submitted clearance form awaiting review.")
    adm = await _admission(db, case.admission_id, lock=True)
    if adm.status in ADMISSION_TERMINAL:
        raise HTTPException(409, "This admission is closed.")
    sub = (await db.execute(select(ClearanceSubmission).where(ClearanceSubmission.case_id == case.id).order_by(ClearanceSubmission.version_no.desc()).limit(1))).scalar_one()
    if decision == "approved":
        # Fee assessment: the obligation is issued (or reused) in the same transaction. Without an active fee structure the approval
        # is refused, so a student is never cleared into a state where payment cannot be offered.
        await obligations.issue_for_admission(db, admin, adm)
    db.add(ClearanceReview(submission_id=sub.id, decision=decision, remark=(remark or None), reviewed_by=admin.id))
    case.status = "approved" if decision == "approved" else "returned_for_correction"
    await db.flush()
    await adm_svc.recompute_status(db, adm)
    audit(db, admin, f"clearance.{decision}", "clearance_case", case.id, new={"admission_id": adm.id, "version": sub.version_no, "status": case.status}, meta={"remark": remark})
    return case


async def reopen(db: AsyncSession, admin, case_id, remark: Optional[str]) -> ClearanceCase:
    """Reopen an APPROVED clearance (SAP administrator only, remark mandatory). The approved submission and its approval are kept; the
    student must upload a new version, which must be reviewed again before payment can start or the admission can be confirmed."""
    from app.core.sap import admission as adm_svc
    remark = need_remark(remark, "A reopening remark")
    case = (await db.execute(select(ClearanceCase).where(ClearanceCase.id == case_id).with_for_update())).scalar_one_or_none()
    if not case:
        raise HTTPException(404, "Clearance case not found.")
    if case.status != "approved":
        raise HTTPException(409, "Only an approved clearance can be reopened.")
    adm = await _admission(db, case.admission_id, lock=True)
    if adm.status in ADMISSION_TERMINAL:
        raise HTTPException(409, "This admission is closed.")
    sub = (await db.execute(select(ClearanceSubmission).where(ClearanceSubmission.case_id == case.id).order_by(ClearanceSubmission.version_no.desc()).limit(1))).scalar_one()
    db.add(ClearanceReview(submission_id=sub.id, decision="reopened", remark=remark, reviewed_by=admin.id))
    case.status = "returned_for_correction"
    await db.flush()
    await adm_svc.recompute_status(db, adm)
    audit(db, admin, "clearance.reopen", "clearance_case", case.id, old={"status": "approved"}, new={"status": case.status, "admission_id": adm.id}, meta={"remark": remark})
    return case
