"""Fee components and VERSIONED fee structures.

A fee structure is keyed by (programme, academic calendar, programme term[, batch]); a batch-specific structure wins over a general one.
Structures are drafts until activated and are never edited afterwards (the database enforces it): a change is a NEW version, and
existing obligations keep their own immutable snapshot. No fee amount, concession, fine or arrears rule is defined by this code:
administrators enter the structures. Money is `Decimal`, two places, INR only."""
import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.sap.money import money
from app.core.sap.sap_audit import audit
from app.models.academic import AcademicCalendar
from app.models.sap import Batch, FeeComponent, FeeStructure, FeeStructureLine, ProgrammeStructure, ProgrammeTerm
from app.core.sap.common import now
from app.models.user import Program

_IST = timezone(timedelta(hours=5, minutes=30))
_CODE_RE = re.compile(r"^[A-Z0-9_]{2,40}$")


def today_ist() -> date:
    return datetime.now(_IST).date()


async def create_component(db: AsyncSession, actor, code: str, name: str) -> FeeComponent:
    code = (code or "").strip().upper()
    name = (name or "").strip()
    if not _CODE_RE.match(code):
        raise HTTPException(422, "Component code must be 2-40 characters: A-Z, 0-9 and underscore.")
    if not name:
        raise HTTPException(422, "A component name is required.")
    c = FeeComponent(code=code, name=name, is_active=True, created_by=actor.id)
    db.add(c)
    await db.flush()
    audit(db, actor, "fee_component.create", "fee_component", c.id, new={"code": code, "name": name})
    return c


async def set_component_active(db: AsyncSession, actor, component_id, active: bool) -> FeeComponent:
    c = await db.get(FeeComponent, component_id)
    if not c:
        raise HTTPException(404, "Fee component not found.")
    c.is_active = active
    await db.flush()
    audit(db, actor, "fee_component.set_active", "fee_component", c.id, new={"is_active": active})
    return c


async def get(db: AsyncSession, structure_id, *, lock: bool = False) -> FeeStructure:
    q = select(FeeStructure).where(FeeStructure.id == structure_id)
    if lock:
        q = q.with_for_update()
    s = (await db.execute(q)).scalar_one_or_none()
    if not s:
        raise HTTPException(404, "Fee structure not found.")
    return s


async def lines_of(db: AsyncSession, structure_id) -> list[tuple[FeeStructureLine, FeeComponent]]:
    return list((await db.execute(
        select(FeeStructureLine, FeeComponent).join(FeeComponent, FeeComponent.id == FeeStructureLine.component_id)
        .where(FeeStructureLine.structure_id == structure_id).order_by(FeeStructureLine.sort_order, FeeComponent.code)
    )).all())


async def _validated_lines(db: AsyncSession, lines: list[dict]) -> list[tuple]:
    if not lines:
        raise HTTPException(422, "A fee structure needs at least one line.")
    seen, out = set(), []
    for i, ln in enumerate(lines):
        comp = await db.get(FeeComponent, ln["component_id"])
        if not comp or not comp.is_active:
            raise HTTPException(422, f"Line {i + 1}: the fee component does not exist or is inactive.")
        if comp.id in seen:
            raise HTTPException(422, f"Line {i + 1}: a component can appear only once.")
        seen.add(comp.id)
        try:
            amt = money(ln["amount"])
        except ValueError:
            raise HTTPException(422, f"Line {i + 1}: invalid amount.")
        if amt < 0:
            raise HTTPException(422, f"Line {i + 1}: an amount cannot be negative.")
        out.append((comp, amt, i))
    return out


async def _next_version(db: AsyncSession, programme_id, calendar_id, term_id, batch_id) -> int:
    q = select(func.max(FeeStructure.version)).where(
        FeeStructure.programme_id == programme_id, FeeStructure.calendar_id == calendar_id, FeeStructure.term_id == term_id)
    q = q.where(FeeStructure.batch_id == batch_id) if batch_id else q.where(FeeStructure.batch_id.is_(None))
    return ((await db.execute(q)).scalar_one() or 0) + 1


async def create_structure(db: AsyncSession, actor, *, programme_id, calendar_id, term_id, batch_id, effective_from, effective_to, lines: list[dict]) -> FeeStructure:
    prog = await db.get(Program, programme_id)
    if not prog or not prog.is_active:
        raise HTTPException(404, "Active programme not found.")
    if not await db.get(AcademicCalendar, calendar_id):
        raise HTTPException(404, "Academic calendar not found.")
    term = await db.get(ProgrammeTerm, term_id)
    st = await db.get(ProgrammeStructure, term.structure_id) if term else None
    if not st or st.programme_id != programme_id:
        raise HTTPException(422, "The term does not belong to that programme.")
    if batch_id:
        b = await db.get(Batch, batch_id)
        if not b or b.programme_id != programme_id:
            raise HTTPException(422, "The batch does not belong to that programme.")
    if effective_from and effective_to and effective_to < effective_from:
        raise HTTPException(422, "The effective end date precedes the start date.")
    checked = await _validated_lines(db, lines)
    s = FeeStructure(programme_id=programme_id, calendar_id=calendar_id, term_id=term_id, batch_id=batch_id or None,
                     version=await _next_version(db, programme_id, calendar_id, term_id, batch_id), status="draft", currency="INR",
                     effective_from=effective_from, effective_to=effective_to, created_by=actor.id)
    db.add(s)
    await db.flush()
    db.add_all([FeeStructureLine(structure_id=s.id, component_id=c.id, amount=a, sort_order=i) for c, a, i in checked])
    await db.flush()
    audit(db, actor, "fee_structure.create", "fee_structure", s.id, new={"programme_id": programme_id, "calendar_id": calendar_id, "term_id": term_id, "version": s.version, "lines": len(checked)})
    return s


async def replace_lines(db: AsyncSession, actor, structure_id, lines: list[dict]) -> FeeStructure:
    s = await get(db, structure_id, lock=True)
    if s.status != "draft":
        raise HTTPException(409, "Only a draft fee structure can be edited. Create a new version instead.")
    checked = await _validated_lines(db, lines)
    for ln, _c in await lines_of(db, s.id):
        await db.delete(ln)
    await db.flush()
    db.add_all([FeeStructureLine(structure_id=s.id, component_id=c.id, amount=a, sort_order=i) for c, a, i in checked])
    await db.flush()
    audit(db, actor, "fee_structure.edit_lines", "fee_structure", s.id, new={"lines": len(checked)})
    return s


async def activate(db: AsyncSession, actor, structure_id) -> FeeStructure:
    s = await get(db, structure_id, lock=True)
    if s.status != "draft":
        raise HTTPException(409, "Only a draft fee structure can be activated.")
    q = select(FeeStructure).where(FeeStructure.programme_id == s.programme_id, FeeStructure.calendar_id == s.calendar_id,
                                   FeeStructure.term_id == s.term_id, FeeStructure.status == "active")
    q = q.where(FeeStructure.batch_id == s.batch_id) if s.batch_id else q.where(FeeStructure.batch_id.is_(None))
    prev = (await db.execute(q.with_for_update())).scalar_one_or_none()
    if prev:
        prev.status = "retired"
        await db.flush()
        audit(db, actor, "fee_structure.retire", "fee_structure", prev.id, new={"status": "retired", "reason": "superseded"})
    s.status, s.activated_at = "active", now()
    await db.flush()
    audit(db, actor, "fee_structure.activate", "fee_structure", s.id, new={"version": s.version, "supersedes": prev.id if prev else None})
    return s


async def retire(db: AsyncSession, actor, structure_id) -> FeeStructure:
    s = await get(db, structure_id, lock=True)
    if s.status == "retired":
        return s
    s.status = "retired"
    await db.flush()
    audit(db, actor, "fee_structure.retire", "fee_structure", s.id, new={"status": "retired"})
    return s


async def new_version(db: AsyncSession, actor, structure_id) -> FeeStructure:
    src = await get(db, structure_id)
    lines = [{"component_id": c.id, "amount": ln.amount} for ln, c in await lines_of(db, src.id)]
    return await create_structure(
        db, actor, programme_id=src.programme_id, calendar_id=src.calendar_id, term_id=src.term_id, batch_id=src.batch_id,
        effective_from=src.effective_from, effective_to=src.effective_to, lines=lines)


async def find_active_structure(db: AsyncSession, programme_id, calendar_id, term_id, batch_id, on: Optional[date] = None) -> Optional[FeeStructure]:
    """The active structure that applies: a batch-specific one beats the general one; effective dates (if set) must contain `on`."""
    on = on or today_ist()
    rows = (await db.execute(
        select(FeeStructure).where(
            FeeStructure.programme_id == programme_id, FeeStructure.calendar_id == calendar_id, FeeStructure.term_id == term_id,
            FeeStructure.status == "active", or_(FeeStructure.batch_id == batch_id, FeeStructure.batch_id.is_(None)),
            or_(FeeStructure.effective_from.is_(None), FeeStructure.effective_from <= on),
            or_(FeeStructure.effective_to.is_(None), FeeStructure.effective_to >= on),
        )
    )).scalars().all()
    rows = sorted(rows, key=lambda s: (s.batch_id is None, -s.version))
    return rows[0] if rows else None
