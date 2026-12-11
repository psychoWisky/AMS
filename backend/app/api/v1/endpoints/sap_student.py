"""SAP Student portal API.

Every route requires a SAP-scoped STUDENT session (`require_sap_student`). The student id ALWAYS comes from the session: no request
field ever names it, and any object that is not the student's own is a 404. Students can apply, upload clearance forms, start a payment,
upload payment proof and read their own records — they cannot change fees, admission status, clearance decisions or payment status."""
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.dependencies import require_sap_student
from app.core.sap import admission as adm_svc
from app.core.sap import clearance, documents, evidence, obligations, payments, progression, verification, views
from app.core.sap.common import sap_txn
from app.db.base import get_db
from app.models.sap import (
    AdmissionEligibility, AdmissionWindow, Batch, ClearanceCase, FeeObligation, OPEN_PAYMENT_STATUSES, Payment, ProgrammeTerm,
    SapFile, SemesterAdmission, StudentProfile,
)
from app.models.user import User

router = APIRouter(prefix="/sap/student", tags=["SAP Student"])


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ApplyBody(_In):
    window_id: UUID


def _iso(dt):
    return dt.isoformat() if dt else None


async def _own_admission(db: AsyncSession, user: User, admission_id) -> SemesterAdmission:
    a = (await db.execute(select(SemesterAdmission).where(SemesterAdmission.id == admission_id, SemesterAdmission.student_id == user.id))).scalar_one_or_none()
    if not a:
        raise HTTPException(404, "Admission not found.")
    return a


_MSG = {
    "created": "Your online payment is being started. Do not start another payment for this fee.",
    "initiated": "Your online payment is in progress. Complete it at the payment gateway, then return here. Do not pay again for this fee.",
    "pending": "The payment gateway has not finished processing your payment yet. Do not pay again; this page updates after the gateway reports back.",
    "gateway_verified": "The payment gateway has reported your payment. It is NOT final until a SAP administrator confirms it; you do not need to pay again.",
    "needs_review": "Your payment is under review by the SAP administrator. Please do NOT make another payment for this fee until the review is finished.",
    "expired": "This payment attempt expired. If money was deducted from your account, do not worry and do not pay again yet: it is checked with the gateway and held for administrator review. Otherwise you may start a new payment.",
    "failed": "This payment attempt did not succeed. If money was deducted, it will be checked with the gateway and held for review. You may start a new payment.",
    "cancelled": "This payment attempt was cancelled. You may start a new payment if the fee is still due.",
    "confirmed": "Your payment has been confirmed by the SAP administrator. Your semester admission itself is confirmed separately by the administrator.",
    "refunded": "This payment has been refunded. It no longer counts towards your admission; if your admission was reopened you must pay again.",
    "refund_in_progress": "A refund of this payment is being processed by the university. Please do not make another payment for this fee until the administrator tells you to.",
    "awaiting_evidence": "Upload the proof of your payment. The payment is not recorded until the administrator verifies it.",
    "awaiting_offline_review": "Your payment proof has been submitted and is waiting for the administrator to verify it.",
    "rejected": "The administrator could not accept this payment proof. See the remark and contact the administrator.",
}


def student_message(p: Payment) -> str:
    """Plain-language state for the student. Never says 'paid'/'successful' before the administrator's confirmation."""
    if getattr(p, "_refund_state", None) == "refunded":
        return _MSG["refunded"]
    if getattr(p, "_refund_state", None) == "in_progress":
        return _MSG["refund_in_progress"]
    if p.status == "needs_review" and p.review_reason in ("duplicate_payment", "obligation_already_paid"):
        return ("A payment was received for a fee that is already paid. It is being reviewed by the SAP administrator; "
                "please do NOT make any further payment and contact the administrator if you have questions.")
    return _MSG.get(p.status, "")


async def _payment_view(db: AsyncSession, p: Payment) -> dict:
    ev_list = []
    latest_remark = None
    display = p.status
    if p.method == "offline":
        for ev, f, rv in await evidence.versions(db, p.id):
            ev_list.append({"version": ev.version_no, "declared_reference": ev.declared_reference, "submitted_at": _iso(ev.submitted_at),
                            "file": {"id": str(f.id), "name": f.original_filename},
                            "review": {"decision": rv.decision, "remark": rv.remark, "reviewed_at": _iso(rv.reviewed_at)} if rv else None})
            if rv and rv.decision in ("returned", "rejected"):
                latest_remark = rv.remark
        if p.status == "awaiting_evidence" and ev_list and ev_list[-1]["review"] and ev_list[-1]["review"]["decision"] == "returned":
            display = "returned_for_correction"        # evidence status, shown to the student; the payment itself is NOT failed
    elif p.status == "gateway_verified":
        display = "verified_awaiting_confirmation"
    rf = await views.latest_refund(db, p.id)
    refund = None
    if rf is not None and rf.status in ("eligible", "submitting", "unknown", "succeeded"):
        refund = {"status": "refunded" if rf.status == "succeeded" else "in_progress", "amount": str(rf.amount), "completed_at": _iso(rf.completed_at)}
    p._refund_state = refund["status"] if refund else None
    return {"refund": refund, "id": str(p.id), "ref": p.merchant_order_ref, "method": p.method, "status": p.status, "display_status": display, "amount": str(p.amount), "currency": p.currency,
            "is_simulated": p.is_simulated, "created_at": _iso(p.created_at), "expires_at": _iso(p.expires_at), "can_cancel": payments.student_can_cancel(p), "confirmed_at": _iso(p.confirmed_at), "evidence": ev_list, "latest_remark": latest_remark,
            "message": student_message(p), "can_retry": p.status in ("failed", "cancelled", "expired", "rejected"), "under_review": p.status == "needs_review"}


async def _admission_view(db: AsyncSession, a: SemesterAdmission) -> dict:
    w = await db.get(AdmissionWindow, a.window_id)
    t = await db.get(ProgrammeTerm, a.target_term_id)
    case = (await db.execute(select(ClearanceCase).where(ClearanceCase.admission_id == a.id))).scalar_one_or_none()
    tpl = await clearance.resolve_template(db, a.window_id)
    history, latest_remark = [], None
    if case:
        for s, f, revs in await clearance.submissions(db, case.id):
            history.append({"version": s.version_no, "file": {"id": str(f.id), "name": f.original_filename, "size_bytes": f.size_bytes}, "submitted_at": _iso(s.submitted_at),
                            "reviews": [{"decision": r.decision, "remark": r.remark, "reviewed_at": _iso(r.reviewed_at)} for r in revs]})
            for r in revs:
                if r.decision in ("returned", "reopened"):
                    latest_remark = r.remark
    ob = await obligations.current_for_admission(db, a.id)
    pays = (await db.execute(select(Payment).where(Payment.obligation_id == ob.id).order_by(Payment.created_at))).scalars().all() if ob else []
    previous = []                          # earlier, REFUNDED payment cycles: kept on the admission as history; they never satisfy the current obligation
    for old in (await db.execute(select(FeeObligation).where(FeeObligation.admission_id == a.id, FeeObligation.status == "refunded").order_by(FeeObligation.created_at))).scalars().all():
        olds = (await db.execute(select(Payment).where(Payment.obligation_id == old.id).order_by(Payment.created_at))).scalars().all()
        previous.append({"obligation_id": str(old.id), "total": str(old.total_amount), "currency": old.currency, "paid_at": _iso(old.paid_at), "payments": [await _payment_view(db, op) for op in olds]})
    open_pay = any(p.status in OPEN_PAYMENT_STATUSES for p in pays)
    cl_ok = await clearance.is_approved(db, a.id)
    payable = bool(ob and ob.status == "issued" and cl_ok and a.status not in ("completed", "rejected", "cancelled", "needs_review") and not open_pay)
    return {
        "id": str(a.id), "status": a.status, "decision_remark": a.decision_remark, "applied_at": _iso(a.applied_at), "confirmed_at": _iso(a.confirmed_at),
        "window": {"id": str(w.id), "name": w.name, "status": w.status} if w else None, "target_term": t.label if t else None,
        "clearance": {"case_id": str(case.id) if case else None, "status": case.status if case else None, "approved": cl_ok, "latest_remark": latest_remark if (case and case.status == "returned_for_correction") else None,
                      "can_upload": bool(case and case.status in ("not_submitted", "returned_for_correction") and a.status not in ("completed", "rejected", "cancelled")),
                      "template": {"version": tpl.version} if tpl else None, "history": history},
        "obligation": {"id": str(ob.id), "total": str(ob.total_amount), "currency": ob.currency, "status": ob.status,
                       "lines": [{"code": l.component_code, "name": l.component_name, "amount": str(l.amount)} for l in await obligations.lines_of(db, ob.id)], "payable": payable} if ob else None,
        "payments": [await _payment_view(db, p) for p in pays],
        "previous_obligations": previous,
        "new_payment_required": bool(previous and ob and ob.status == "issued"),
    }


# ── overview ────────────────────────────────────────────────────────────────────────────────────────────────────────────

@router.get("/status")
async def my_status(db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    prof = await db.get(StudentProfile, user.id)
    cur = await progression.get_current(db, user.id)
    term = await db.get(ProgrammeTerm, cur.term_id) if cur else None
    batch = await db.get(Batch, prof.batch_id) if prof else None
    adm_by_window = {a.window_id: a for a in (await db.execute(select(SemesterAdmission).where(SemesterAdmission.student_id == user.id))).scalars().all()}
    wins = (await db.execute(
        select(AdmissionWindow).join(AdmissionEligibility, AdmissionEligibility.window_id == AdmissionWindow.id)
        .where(AdmissionEligibility.student_id == user.id, AdmissionEligibility.state == "eligible", AdmissionWindow.status != "draft")
        .order_by(AdmissionWindow.created_at.desc())
    )).scalars().all()
    out = []
    for w in wins:
        t = await db.get(ProgrammeTerm, w.target_term_id)
        a = adm_by_window.get(w.id)
        out.append({"id": str(w.id), "name": w.name, "status": w.status, "target_term": t.label if t else None, "admission_id": str(a.id) if a else None,
                    "admission_status": a.status if a else None, "can_apply": w.status == "open" and a is None})
    return {
        "student": {"id": str(user.id), "name": user.full_name, "roll": user.student_roll},
        "profile": {"batch": batch.name if batch else None} if prof else None, "current_term": {"label": term.label, "sequence_no": term.sequence_no} if term else None,
        "windows": out,
    }


@router.get("/admissions")
async def my_admissions(db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    rows = (await db.execute(select(SemesterAdmission).where(SemesterAdmission.student_id == user.id).order_by(SemesterAdmission.applied_at.desc()))).scalars().all()
    return [await _admission_view(db, a) for a in rows]


@router.post("/admissions", status_code=201)
async def apply(body: ApplyBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    async with sap_txn(db):
        a = await adm_svc.apply(db, user, body.window_id)
        await db.commit()
    return await _admission_view(db, a)


@router.get("/admissions/{admission_id}")
async def my_admission(admission_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    return await _admission_view(db, await _own_admission(db, user, admission_id))


# ── clearance ───────────────────────────────────────────────────────────────────────────────────────────────────────────

@router.get("/admissions/{admission_id}/clearance-template")
async def clearance_template(admission_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    a = await _own_admission(db, user, admission_id)
    tpl = await clearance.resolve_template(db, a.window_id)
    f = await db.get(SapFile, tpl.file_id) if tpl else None
    if not f:
        raise HTTPException(404, "The prescribed clearance form has not been published yet.")
    return documents.file_response(f)


@router.post("/admissions/{admission_id}/clearance", status_code=201)
async def upload_clearance(admission_id: UUID, file: UploadFile = File(...), note: Optional[str] = Form(None),
                           db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    async with documents.upload_scope(db):
        async with sap_txn(db):
            sub = await clearance.submit(db, user, admission_id, file, note)
            await db.commit()
    return {"version": sub.version_no, "submitted_at": _iso(sub.submitted_at)}


@router.get("/files/{file_id}")
async def download_my_file(file_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    f = await db.get(SapFile, file_id)
    if not f or not documents.student_may_read(f, user.id):
        raise HTTPException(404, "File not found.")
    return documents.file_response(f)


# ── payments ────────────────────────────────────────────────────────────────────────────────────────────────────────────

@router.get("/offline-instructions")
async def offline_instructions(user: User = Depends(require_sap_student)):
    """The institution's approved offline payment instructions, exactly as configured. Empty until AVFU supplies them."""
    return {"instructions": settings.SAP_OFFLINE_PAYMENT_INSTRUCTIONS or None}


@router.post("/obligations/{obligation_id}/payments/online", status_code=201)
async def start_online_payment(obligation_id: UUID, request: Request, response: Response, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
                               db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    """Starts (or, for a repeated Idempotency-Key, returns) the online payment for the FULL obligation amount."""
    # The student's browser, as the gateway may require it (BillDesk `device`): the address uvicorn resolved (`request.client`, which honours only the
    # proxies it was told to trust), never a header read here.
    device = {"client_ip": request.client.host if request.client else None, "user_agent": request.headers.get("user-agent"), "accept_header": request.headers.get("accept")}
    async with sap_txn(db):
        p, instruction, created = await payments.initiate_online(db, user, obligation_id, idempotency_key, device)
    view = await _payment_view(db, p)
    view["checkout"] = {"kind": instruction.kind, "url": instruction.url, "method": instruction.method, "fields": dict(instruction.fields)} if instruction else None
    view["created"] = created
    response.headers["Cache-Control"] = "no-store"                  # the checkout instruction may carry a one-order gateway token
    return view


@router.post("/obligations/{obligation_id}/payments/offline", status_code=201)
async def start_offline_payment(obligation_id: UUID, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
                                db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    async with sap_txn(db):
        p, created = await payments.initiate_offline(db, user, obligation_id, idempotency_key)
        await db.commit()
    view = await _payment_view(db, p)
    view["created"] = created
    return view


@router.post("/payments/{payment_id}/evidence", status_code=201)
async def upload_evidence(payment_id: UUID, file: UploadFile = File(...), declared_reference: Optional[str] = Form(None), note: Optional[str] = Form(None),
                          db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    async with documents.upload_scope(db):
        async with sap_txn(db):
            ev = await evidence.submit(db, user, payment_id, file, declared_reference, note)
            await db.commit()
    return {"version": ev.version_no, "submitted_at": _iso(ev.submitted_at)}


@router.post("/payments/{payment_id}/cancel")
async def cancel_payment(payment_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    async with sap_txn(db):
        p = await payments.cancel(db, user, payment_id)
        await db.commit()
    return await _payment_view(db, p)


@router.get("/payments")
async def my_payments(db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    rows = (await db.execute(select(Payment).where(Payment.student_id == user.id).order_by(Payment.created_at.desc()))).scalars().all()
    return [await _payment_view(db, p) for p in rows]


@router.get("/payments/by-ref/{ref}")
async def payment_by_ref(ref: str, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    """Status of one of the student's own payments. For an in-flight online payment this triggers a (rate-limited) authoritative
    server-side verification — the status shown never comes from the browser or the return URL."""
    p = (await db.execute(select(Payment).where(Payment.merchant_order_ref == ref[:64], Payment.student_id == user.id))).scalar_one_or_none()
    if not p:
        raise HTTPException(404, "Payment not found.")
    if p.method == "online" and p.status in ("created", "initiated", "pending"):
        pid = p.id                                       # captured first: a rollback below expires `p`
        try:
            async with sap_txn(db):
                await verification.verify_on_demand(db, pid, "system")
        except HTTPException:
            await db.rollback()                          # an unavailable gateway must not break the status page
        p = (await db.execute(select(Payment).where(Payment.id == pid).execution_options(populate_existing=True))).scalar_one()
    return await _payment_view(db, p)
