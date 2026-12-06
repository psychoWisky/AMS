"""SAP Administrator: admission windows, eligibility, admissions (final confirmation), clearance review, templates, documents, audit.

Every route requires a SAP-scoped SAP Administrator session. Document reads by administrators are audited."""
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import require_sap_admin
from app.core.sap import views, admission as adm_svc, expiry
from app.core.sap import clearance, documents, obligations, windows
from app.models.sap import AdmissionStandingCheck, RepeatPlacement
from app.core.sap.common import sap_txn
from app.core.sap.sap_audit import audit
from app.db.base import get_db
from app.models.audit import AuditLog
from app.models.sap import (
    AdmissionReopening, AdmissionWindow, Batch, ClearanceCase, ClearanceFormTemplate, FeeObligation, FinanceRequest, Payment, ProgrammeTerm, Refund, SapFile,
    SemesterAdmission,
)
from app.models.user import User

router = APIRouter(prefix="/sap/admin", tags=["SAP Admin - admissions"])


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WindowCreate(_In):
    name: str = Field(min_length=1, max_length=200)
    college_id: UUID
    programme_id: UUID
    calendar_id: UUID
    batch_id: UUID
    target_term_id: UUID
    ams_semester_id: Optional[UUID] = None       # required for Master's / PhD windows: the AMS semester this window admits to


class WindowSemester(_In):
    ams_semester_id: UUID


class EligibilityItem(_In):
    student_id: UUID
    state: str
    reason: Optional[str] = None


class EligibilityBody(_In):
    decisions: List[EligibilityItem] = Field(min_length=1, max_length=500)


class Remark(_In):
    remark: Optional[str] = None


def _iso(dt):
    return dt.isoformat() if dt else None


def _window_dict(w: AdmissionWindow) -> dict:
    return {"id": str(w.id), "name": w.name, "college_id": str(w.college_id), "programme_id": str(w.programme_id), "calendar_id": str(w.calendar_id),
            "batch_id": str(w.batch_id), "target_term_id": str(w.target_term_id), "ams_semester_id": str(w.ams_semester_id) if w.ams_semester_id else None, "status": w.status, "opened_at": _iso(w.opened_at), "closed_at": _iso(w.closed_at)}


# ── windows and eligibility ─────────────────────────────────────────────────────────────────────────────────────────────

@router.get("/windows")
async def list_windows(status: Optional[str] = None, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    q = select(AdmissionWindow).order_by(AdmissionWindow.created_at.desc())
    if status:
        q = q.where(AdmissionWindow.status == status)
    out = []
    for w in (await db.execute(q)).scalars().all():
        d = _window_dict(w)
        d["admissions"] = (await db.execute(select(func.count()).select_from(SemesterAdmission).where(SemesterAdmission.window_id == w.id))).scalar_one()
        b, t = await db.get(Batch, w.batch_id), await db.get(ProgrammeTerm, w.target_term_id)
        d["batch_name"], d["target_term_label"] = (b.name if b else None), (t.label if t else None)
        out.append(d)
    return out


@router.post("/windows", status_code=201)
async def create_window(body: WindowCreate, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        w = await windows.create_window(db, user, **body.model_dump())
        await db.commit()
    return _window_dict(w)


@router.get("/windows/{window_id}")
async def get_window(window_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    return _window_dict(await windows.get(db, window_id))


@router.put("/windows/{window_id}/ams-semester")
async def set_window_semester(window_id: UUID, body: WindowSemester, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Fill in the AMS semester of a window created before the AMS-SAP integration (or correct it while no admission exists)."""
    async with sap_txn(db):
        w = await windows.set_window_semester(db, user, window_id, body.ams_semester_id)
        await db.commit()
    return _window_dict(w)


@router.post("/windows/{window_id}/open")
async def open_window(window_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        w = await windows.open_window(db, user, window_id)
        await db.commit()
    return _window_dict(w)


@router.post("/windows/{window_id}/close")
async def close_window(window_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        w = await windows.close_window(db, user, window_id)
        await db.commit()
    return _window_dict(w)


@router.get("/windows/{window_id}/candidates")
async def window_candidates(window_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """The review list for eligibility: every student of the window's batch with objective blockers. It decides nothing."""
    return await windows.candidates(db, window_id)


@router.post("/windows/{window_id}/eligibility")
async def set_eligibility(window_id: UUID, body: EligibilityBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        results = await windows.set_eligibility(db, user, window_id, [d.model_dump() for d in body.decisions])
        await db.commit()
    return {"ok_count": sum(r["ok"] for r in results), "error_count": sum(not r["ok"] for r in results), "results": results}


# ── admissions ──────────────────────────────────────────────────────────────────────────────────────────────────────────

async def _admission_row(db: AsyncSession, a: SemesterAdmission) -> dict:
    s = await db.get(User, a.student_id)
    w = await db.get(AdmissionWindow, a.window_id)
    t = await db.get(ProgrammeTerm, a.target_term_id)
    case = (await db.execute(select(ClearanceCase).where(ClearanceCase.admission_id == a.id))).scalar_one_or_none()
    ob = await obligations.current_for_admission(db, a.id)
    # AMS-SAP integration: a repeat student is highlighted, and the latest academic-standing snapshot the admission relied on is shown
    rp = (await db.execute(select(RepeatPlacement).where(RepeatPlacement.student_id == a.student_id, RepeatPlacement.window_id == a.window_id,
                                                         RepeatPlacement.status.in_(("placed", "readmitted"))).limit(1))).scalar_one_or_none()
    sc = (await db.execute(select(AdmissionStandingCheck).where(AdmissionStandingCheck.admission_id == a.id).order_by(AdmissionStandingCheck.checked_at.desc()).limit(1))).scalar_one_or_none()
    return {
        "repeat_student": rp is not None, "repeat_placement_status": rp.status if rp else None,
        "standing": {"stage": sc.stage, "state": sc.state, "f_count": sc.f_count, "f_limit": sc.f_limit, "result_version": sc.result_version, "allowed": sc.allowed,
                     "checked_at": _iso(sc.checked_at)} if sc else None,
        "id": str(a.id), "status": a.status, "student": {"id": str(s.id), "name": s.full_name, "roll": s.student_roll, "email": s.email} if s else None,
        "window": {"id": str(w.id), "name": w.name} if w else None, "target_term": t.label if t else None,
        "clearance_status": case.status if case else None, "clearance_case_id": str(case.id) if case else None,
        "obligation": {"id": str(ob.id), "total": str(ob.total_amount), "currency": ob.currency, "status": ob.status} if ob else None,
        "applied_at": _iso(a.applied_at), "payment_confirmed_at": _iso(a.payment_confirmed_at), "confirmed_at": _iso(a.confirmed_at),
        "decision_remark": a.decision_remark, "reopen_count": a.reopen_count, "rejected_at": _iso(a.rejected_at),
    }


@router.get("/admissions")
async def list_admissions(
    status: Optional[str] = None, window_id: Optional[UUID] = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin),
):
    q = select(SemesterAdmission)
    if status:
        q = q.where(SemesterAdmission.status == status)
    if window_id:
        q = q.where(SemesterAdmission.window_id == window_id)
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = (await db.execute(q.order_by(SemesterAdmission.applied_at.desc()).limit(limit).offset(offset))).scalars().all()
    return {"total": total, "items": [await _admission_row(db, a) for a in rows]}


@router.get("/admissions/{admission_id}")
async def admission_detail(admission_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    a = await adm_svc.get(db, admission_id)
    d = await _admission_row(db, a)
    ob = await obligations.current_for_admission(db, a.id)
    d["obligation_lines"] = [{"code": l.component_code, "name": l.component_name, "amount": str(l.amount)} for l in (await obligations.lines_of(db, ob.id))] if ob else []
    pays = (await db.execute(select(Payment).where(Payment.obligation_id == ob.id).order_by(Payment.created_at))).scalars().all() if ob else []
    d["payments"] = [{"id": str(p.id), "method": p.method, "status": p.status, "amount": str(p.amount), "ref": p.merchant_order_ref, "is_simulated": p.is_simulated, "created_at": _iso(p.created_at),
                      "review_reason": p.review_reason} for p in pays]
    d["finance_clearances"] = [await views.request_dict(db, fr) for fr in (await db.execute(select(FinanceRequest).where(
        FinanceRequest.kind == "reopen_clearance", FinanceRequest.admission_id == a.id).order_by(FinanceRequest.requested_at))).scalars().all()]
    d["refunds"] = [views.refund_dict(r) for r in (await db.execute(select(Refund).join(Payment, Payment.id == Refund.payment_id).join(FeeObligation, FeeObligation.id == Payment.obligation_id)
                                                                   .where(FeeObligation.admission_id == a.id).order_by(Refund.created_at))).scalars().all()]
    d["obligation_history"] = [{"id": str(o.id), "status": o.status, "total": str(o.total_amount), "created_at": _iso(o.created_at), "paid_at": _iso(o.paid_at)}
                               for o in (await db.execute(select(FeeObligation).where(FeeObligation.admission_id == a.id).order_by(FeeObligation.created_at))).scalars().all()]
    d["reopenings"] = [{"seq": r.seq, "reopened_by": str(r.reopened_by), "reopened_at": _iso(r.reopened_at), "remark": r.remark, "new_status": r.new_status,
                        "rejected_by": str(r.rejected_by) if r.rejected_by else None, "rejected_at": _iso(r.rejected_at), "rejection_remark": r.rejection_remark}
                       for r in (await db.execute(select(AdmissionReopening).where(AdmissionReopening.admission_id == a.id).order_by(AdmissionReopening.seq))).scalars().all()]
    return d


@router.post("/admissions/{admission_id}/confirm")
async def confirm_admission(admission_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """FINAL admission confirmation: re-checks clearance and the confirmed payment inside the transaction, then advances progression."""
    async with sap_txn(db):
        adm, already, blocked = await adm_svc.confirm(db, user, admission_id)
        await db.commit()
    if blocked:
        raise HTTPException(409, blocked)
    return {"admission_id": str(adm.id), "status": adm.status, "already_confirmed": already}


@router.post("/admissions/{admission_id}/reject")
async def reject_admission(admission_id: UUID, body: Remark, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    await expiry.resolve_expired_for_admission(db, admission_id)     # settle past-deadline payments first (expired / late success -> needs_review)
    async with sap_txn(db):
        adm = await adm_svc.close(db, user, admission_id, "reject", body.remark)
        await db.commit()
    return {"admission_id": str(adm.id), "status": adm.status}


@router.post("/admissions/{admission_id}/reopen")
async def reopen_admission(admission_id: UUID, body: Remark, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Reopen a REJECTED admission (mandatory remark). The same admission returns to the status implied by its clearance and confirmed payment;
    the admission window must still be open and everything is re-validated. Nothing is created or deleted (no new obligation or payment)."""
    async with sap_txn(db):
        adm = await adm_svc.reopen(db, user, admission_id, body.remark)
        await db.commit()
    return {"admission_id": str(adm.id), "status": adm.status, "reopen_count": adm.reopen_count}


@router.post("/admissions/{admission_id}/cancel")
async def cancel_admission(admission_id: UUID, body: Remark, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    await expiry.resolve_expired_for_admission(db, admission_id)     # settle past-deadline payments first (expired / late success -> needs_review)
    async with sap_txn(db):
        adm = await adm_svc.close(db, user, admission_id, "cancel", body.remark)
        await db.commit()
    return {"admission_id": str(adm.id), "status": adm.status}


# ── clearance ───────────────────────────────────────────────────────────────────────────────────────────────────────────

def _file_dict(f: SapFile) -> dict:
    return {"id": str(f.id), "name": f.original_filename, "size_bytes": f.size_bytes, "sha256": f.sha256, "uploaded_at": _iso(f.uploaded_at)}


async def clearance_history(db: AsyncSession, case: ClearanceCase) -> list[dict]:
    out = []
    for s, f, revs in await clearance.submissions(db, case.id):
        out.append({
            "id": str(s.id), "version": s.version_no, "file": _file_dict(f), "student_note": s.student_note,
            "submitted_by": str(s.submitted_by), "submitted_at": _iso(s.submitted_at),
            "reviews": [{"id": str(r.id), "decision": r.decision, "remark": r.remark, "reviewed_by": str(r.reviewed_by), "reviewed_at": _iso(r.reviewed_at)} for r in revs],
        })
    return out


@router.get("/clearance")
async def clearance_queue(status: Optional[str] = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                          db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Default queue = forms awaiting review (submitted / resubmitted). Pass `status` for any other case status."""
    q = select(ClearanceCase)
    q = q.where(ClearanceCase.status == status) if status else q.where(ClearanceCase.status.in_(("submitted", "resubmitted")))
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    out = []
    for c in (await db.execute(q.order_by(ClearanceCase.updated_at).limit(limit).offset(offset))).scalars().all():
        a = await db.get(SemesterAdmission, c.admission_id)
        s = await db.get(User, a.student_id)
        out.append({"case_id": str(c.id), "status": c.status, "admission_id": str(a.id), "admission_status": a.status, "updated_at": _iso(c.updated_at),
                    "student": {"id": str(s.id), "name": s.full_name, "roll": s.student_roll}})
    return {"total": total, "items": out}


@router.get("/clearance/{case_id}")
async def clearance_detail(case_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    c = await db.get(ClearanceCase, case_id)
    if not c:
        raise HTTPException(404, "Clearance case not found.")
    a = await db.get(SemesterAdmission, c.admission_id)
    s = await db.get(User, a.student_id)
    return {"case_id": str(c.id), "status": c.status, "admission_id": str(a.id), "admission_status": a.status,
            "student": {"id": str(s.id), "name": s.full_name, "roll": s.student_roll, "email": s.email}, "history": await clearance_history(db, c)}


@router.post("/clearance/{case_id}/approve")
async def approve_clearance(case_id: UUID, body: Remark, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        c = await clearance.review(db, user, case_id, "approved", body.remark)
        await db.commit()
    return {"case_id": str(c.id), "status": c.status}


@router.post("/clearance/{case_id}/return")
async def return_clearance(case_id: UUID, body: Remark, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        c = await clearance.review(db, user, case_id, "returned", body.remark)
        await db.commit()
    return {"case_id": str(c.id), "status": c.status}


@router.post("/clearance/{case_id}/reopen")
async def reopen_clearance(case_id: UUID, body: Remark, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        c = await clearance.reopen(db, user, case_id, body.remark)
        await db.commit()
    return {"case_id": str(c.id), "status": c.status}


# ── clearance form templates ────────────────────────────────────────────────────────────────────────────────────────────

@router.get("/clearance-templates")
async def list_templates(db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    rows = (await db.execute(select(ClearanceFormTemplate, SapFile).join(SapFile, SapFile.id == ClearanceFormTemplate.file_id)
                             .order_by(ClearanceFormTemplate.published_at.desc()))).all()
    return [{"id": str(t.id), "window_id": str(t.window_id) if t.window_id else None, "version": t.version, "is_active": t.is_active,
             "note": t.note, "published_at": _iso(t.published_at), "file": _file_dict(f)} for t, f in rows]


@router.post("/clearance-templates", status_code=201)
async def publish_template(
    file: UploadFile = File(...), window_id: Optional[UUID] = Form(None), note: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin),
):
    """Publish AVFU's prescribed clearance form (a PDF) as a versioned template, per window or as the global default."""
    async with documents.upload_scope(db):
        async with sap_txn(db):
            if window_id:
                await windows.get(db, window_id)
            t = await clearance.publish_template(db, user, window_id, file, note)
            await db.commit()
    return {"id": str(t.id), "version": t.version, "window_id": str(t.window_id) if t.window_id else None}


# ── documents (admin read access is audited) and the audit trail ────────────────────────────────────────────────────────

@router.get("/files/{file_id}")
async def download_file(file_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    f = await db.get(SapFile, file_id)
    if not f:
        raise HTTPException(404, "File not found.")
    audit(db, user, "file.read", "sap_file", f.id, meta={"kind": f.kind, "owner_student_id": f.owner_student_id})
    await db.commit()
    return documents.file_response(f)


@router.get("/audit")
async def audit_trail(entity_type: Optional[str] = None, entity_id: Optional[str] = None, action: Optional[str] = None,
                      limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                      db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    q = select(AuditLog).where(AuditLog.action.like("sap.%"))
    if entity_type:
        q = q.where(AuditLog.entity_type == entity_type)
    if entity_id:
        q = q.where(AuditLog.entity_id == entity_id)
    if action:
        q = q.where(AuditLog.action == action)
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = (await db.execute(q.order_by(AuditLog.created_at.desc()).limit(limit).offset(offset))).scalars().all()
    return {"total": total, "items": [{"id": str(r.id), "action": r.action, "entity_type": r.entity_type, "entity_id": r.entity_id, "user_id": str(r.user_id) if r.user_id else None,
                                       "role_context": r.role_context, "old_value": r.old_value, "new_value": r.new_value, "metadata": r.metadata_, "created_at": _iso(r.created_at)} for r in rows]}
