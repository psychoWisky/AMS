"""Offline payment evidence and the administrator's SINGLE verify-and-confirm action.

The student pays by an institution-approved offline method and uploads proof. A receipt is NOT proof of payment: the payment stays
unverified until a SAP administrator checks the proof against institutional records. The administrator then does ONE of:
  * confirm  - verification AND confirmation in a single action (the offline evidence is accepted, the payment is confirmed, the
               obligation becomes paid). The administrator must attest that the proof was verified against the records;
  * return   - correction requested; remark mandatory; the payment goes back to `awaiting_evidence`. This is NOT a failed transaction;
  * reject   - final refusal; remark mandatory; the payment becomes `rejected` (the student may start a new payment).
Every evidence version (file, submitter, time) and every decision (reviewer, time, remark) is preserved; nothing is overwritten."""
from typing import Optional

from fastapi import HTTPException, UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.sap import clearance, documents, payments
from app.core.sap.common import need_remark
from app.core.sap.sap_audit import audit
from app.models.sap import (
    ADMISSION_TERMINAL, FeeObligation, Payment, PaymentEvidence, PaymentEvidenceReview, SapFile, SemesterAdmission,
)


async def versions(db: AsyncSession, payment_id) -> list[tuple[PaymentEvidence, SapFile, Optional[PaymentEvidenceReview]]]:
    rows = (await db.execute(
        select(PaymentEvidence, SapFile).join(SapFile, SapFile.id == PaymentEvidence.file_id)
        .where(PaymentEvidence.payment_id == payment_id).order_by(PaymentEvidence.version_no)
    )).all()
    out = []
    for ev, f in rows:
        rv = (await db.execute(select(PaymentEvidenceReview).where(PaymentEvidenceReview.evidence_id == ev.id))).scalar_one_or_none()
        out.append((ev, f, rv))
    return out


async def submit(db: AsyncSession, student, payment_id, upload: UploadFile, declared_reference: Optional[str], note: Optional[str]) -> PaymentEvidence:
    p = await payments.lock_payment(db, payment_id)
    if p.student_id != student.id or p.method != "offline":
        raise HTTPException(404, "Payment not found.")
    if p.status == "awaiting_offline_review":
        raise HTTPException(409, "Your proof of payment is awaiting review.")
    if p.status != "awaiting_evidence":
        raise HTTPException(409, "Proof of payment can no longer be submitted for this payment.")
    ob = (await db.execute(select(FeeObligation).where(FeeObligation.id == p.obligation_id).with_for_update())).scalar_one()
    adm = (await db.execute(select(SemesterAdmission).where(SemesterAdmission.id == ob.admission_id))).scalar_one()
    if ob.status != "issued" or adm.status in ADMISSION_TERMINAL:
        raise HTTPException(409, "This fee is no longer payable.")
    if not await clearance.is_approved(db, adm.id):
        raise HTTPException(409, "Your clearance form must be approved before payment evidence can be submitted.")
    data, sha = await documents.read_validated_pdf(upload)
    ref = (declared_reference or "").strip()[:100] or None
    version = ((await db.execute(select(func.max(PaymentEvidence.version_no)).where(PaymentEvidence.payment_id == p.id))).scalar_one() or 0) + 1
    f = documents.create_file(db, data=data, sha256=sha, original_filename=upload.filename, kind="payment_evidence", owner_student_id=student.id, uploaded_by=student.id)
    await db.flush()
    ev = PaymentEvidence(payment_id=p.id, version_no=version, file_id=f.id, declared_reference=ref, student_note=((note or "").strip() or None), submitted_by=student.id)
    db.add(ev)
    await db.flush()
    await payments.record_transition(db, p, "awaiting_offline_review", "student", student.id, f"proof of payment submitted (version {version})")
    audit(db, student, "evidence.submit", "payment_evidence", ev.id, new={"payment_id": p.id, "version": version, "file_id": f.id, "sha256": sha}, actor_kind="STUDENT")
    return ev


async def review(db: AsyncSession, admin, payment_id, decision: str, remark: Optional[str], verified_against_records: bool) -> tuple[Payment, bool]:
    """Returns (payment, already_confirmed). `decision` is confirm | return | reject."""
    if decision not in ("confirm", "return", "reject"):
        raise HTTPException(422, "Decision must be confirm, return or reject.")
    if decision in ("return", "reject"):
        remark = need_remark(remark, "A remark")
    p = await payments.lock_payment(db, payment_id)
    if p.method != "offline":
        raise HTTPException(404, "Offline payment not found.")
    if p.status == "confirmed" and decision == "confirm":
        return p, True
    if p.status != "awaiting_offline_review":
        raise HTTPException(409, f"The payment is not awaiting evidence review (status: {p.status}).")
    latest = (await db.execute(select(PaymentEvidence).where(PaymentEvidence.payment_id == p.id).order_by(PaymentEvidence.version_no.desc()).limit(1))).scalar_one_or_none()
    if latest is None or (await db.execute(select(PaymentEvidenceReview.id).where(PaymentEvidenceReview.evidence_id == latest.id))).first():
        raise HTTPException(409, "There is no unreviewed proof of payment.")
    if decision == "confirm":
        if not verified_against_records:
            raise HTTPException(422, "You must attest that the proof was verified against the institution's payment records.")
        db.add(PaymentEvidenceReview(evidence_id=latest.id, decision="accepted", remark=(remark or "").strip() or None, verified_against_records=True, reviewed_by=admin.id))
        await db.flush()
        await payments.confirm_payment_core(db, admin, p, basis="offline_records_review", evidence_id=latest.id, remark=remark)
        audit(db, admin, "evidence.accept", "payment_evidence", latest.id, new={"payment_id": p.id, "version": latest.version_no})
    elif decision == "return":
        db.add(PaymentEvidenceReview(evidence_id=latest.id, decision="returned", remark=remark, reviewed_by=admin.id))
        await db.flush()
        await payments.record_transition(db, p, "awaiting_evidence", "admin", admin.id, "returned for correction")
        audit(db, admin, "evidence.return", "payment_evidence", latest.id, new={"payment_id": p.id, "version": latest.version_no}, meta={"remark": remark})
    else:
        db.add(PaymentEvidenceReview(evidence_id=latest.id, decision="rejected", remark=remark, reviewed_by=admin.id))
        await db.flush()
        await payments.record_transition(db, p, "rejected", "admin", admin.id, "evidence rejected")
        audit(db, admin, "evidence.reject", "payment_evidence", latest.id, new={"payment_id": p.id, "version": latest.version_no}, meta={"remark": remark})
    return p, False
