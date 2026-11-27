"""Fee obligations: what the student owes for ONE admission. Issued when clearance is approved, as an immutable snapshot of the
applicable fee structure's lines (the structure may change later without affecting it). Full payment only. `paid` is set exclusively by
an administrator's payment confirmation (`payments.confirm_payment_core`); the database refuses it otherwise."""
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.sap import fees
from app.core.sap.money import CURRENCY, total
from app.core.sap.sap_audit import audit
from app.models.sap import AdmissionWindow, FeeObligation, FeeObligationLine, LIVE_OBLIGATION_EXCLUDED, SemesterAdmission


async def current_for_admission(db: AsyncSession, admission_id, *, lock: bool = False):
    q = select(FeeObligation).where(FeeObligation.admission_id == admission_id, FeeObligation.status.notin_(LIVE_OBLIGATION_EXCLUDED))      # `refunded` is history
    if lock:
        q = q.with_for_update()
    return (await db.execute(q)).scalar_one_or_none()


async def lines_of(db: AsyncSession, obligation_id) -> list[FeeObligationLine]:
    return list((await db.execute(
        select(FeeObligationLine).where(FeeObligationLine.obligation_id == obligation_id).order_by(FeeObligationLine.sort_order)
    )).scalars().all())


async def issue_for_admission(db: AsyncSession, actor, adm: SemesterAdmission) -> FeeObligation:
    """Issue the obligation for an admission, or return the existing one (re-approval after a reopened clearance reuses it)."""
    existing = await current_for_admission(db, adm.id, lock=True)
    if existing:
        return existing
    w = await db.get(AdmissionWindow, adm.window_id)
    st = await fees.find_active_structure(db, w.programme_id, w.calendar_id, w.target_term_id, w.batch_id)
    if st is None:
        raise HTTPException(409, "No active fee structure applies to this admission. Configure and activate one before approving clearance.")
    lines = await fees.lines_of(db, st.id)
    amount = total([ln.amount for ln, _c in lines])
    if amount <= 0:
        raise HTTPException(409, "The applicable fee structure has a zero total.")
    ob = FeeObligation(student_id=adm.student_id, admission_id=adm.id, structure_id=st.id, currency=CURRENCY, total_amount=amount, status="issued")
    db.add(ob)
    await db.flush()
    db.add_all([FeeObligationLine(obligation_id=ob.id, component_code=c.code, component_name=c.name, amount=ln.amount, sort_order=i)
                for i, (ln, c) in enumerate(lines)])
    await db.flush()
    audit(db, actor, "obligation.issue", "fee_obligation", ob.id, new={"admission_id": adm.id, "structure_id": st.id, "structure_version": st.version, "total": amount})
    return ob
