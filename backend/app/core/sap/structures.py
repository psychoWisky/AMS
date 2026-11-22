"""Programme semester structures: versioned, validated, immutable once active (the database enforces it too, migration 0058).

A structure is created as a DRAFT with its terms, can be edited only while draft, is ACTIVATED (validated), and is changed later only
by CLONING it into a new draft version. Students bind to a specific structure version, so a new version never changes existing students."""
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.sap.common import now
from app.core.sap.sap_audit import audit
from app.models.sap import ProgrammeStructure, ProgrammeTerm, StudentProfile
from app.models.user import Program


def validate_terms(terms: list[dict]) -> list[str]:
    """Pure validation. Returns a list of human-readable problems (empty = valid).
    Rules: at least one term; sequence_no is exactly 1..n; years start at 1 and advance by 0 or 1; the term-in-year restarts at 1 in a
    new year and increases by 1 within a year; exactly one final term and it is the last; labels are non-blank; durations positive."""
    errs: list[str] = []
    if not terms:
        return ["A structure needs at least one term."]
    ordered = sorted(terms, key=lambda t: t.get("sequence_no", 0))
    if [t.get("sequence_no") for t in ordered] != list(range(1, len(ordered) + 1)):
        errs.append("Term sequence numbers must be exactly 1..n with no gaps or duplicates.")
        return errs
    prev_year, prev_slot = 0, 0
    for t in ordered:
        label = (t.get("label") or "").strip()
        if not label or len(label) > 100:
            errs.append(f"Term {t['sequence_no']}: a label (max 100 characters) is required.")
        y, s = t.get("year_no"), t.get("term_in_year")
        if not isinstance(y, int) or not isinstance(s, int) or y < 1 or s < 1:
            errs.append(f"Term {t['sequence_no']}: year and term-in-year must be positive integers.")
            continue
        if y == prev_year:
            if s != prev_slot + 1:
                errs.append(f"Term {t['sequence_no']}: terms within year {y} must be numbered 1, 2, 3 …")
        elif y == prev_year + 1:
            if s != 1:
                errs.append(f"Term {t['sequence_no']}: the first term of year {y} must be term 1.")
        else:
            errs.append(f"Term {t['sequence_no']}: years must start at 1 and advance one at a time.")
        prev_year, prev_slot = y, s
        d = t.get("duration_months")
        if d is not None and (not isinstance(d, int) or d <= 0):
            errs.append(f"Term {t['sequence_no']}: duration must be a positive number of months.")
    finals = [t for t in ordered if t.get("is_final")]
    if len(finals) != 1 or finals[0]["sequence_no"] != len(ordered):
        errs.append("Exactly one term must be final, and it must be the last term.")
    return errs


def _term_rows(structure_id, terms: list[dict]) -> list[ProgrammeTerm]:
    return [ProgrammeTerm(
        structure_id=structure_id, sequence_no=t["sequence_no"], year_no=t["year_no"], term_in_year=t["term_in_year"],
        label=t["label"].strip(), duration_months=t.get("duration_months"), is_final=bool(t.get("is_final")),
    ) for t in terms]


async def get(db: AsyncSession, structure_id, *, lock: bool = False) -> ProgrammeStructure:
    q = select(ProgrammeStructure).where(ProgrammeStructure.id == structure_id)
    if lock:
        q = q.with_for_update()
    s = (await db.execute(q)).scalar_one_or_none()
    if not s:
        raise HTTPException(404, "Structure not found.")
    return s


async def terms_of(db: AsyncSession, structure_id) -> list[ProgrammeTerm]:
    return list((await db.execute(
        select(ProgrammeTerm).where(ProgrammeTerm.structure_id == structure_id).order_by(ProgrammeTerm.sequence_no)
    )).scalars().all())


async def _next_version(db: AsyncSession, programme_id, name: str) -> int:
    return ((await db.execute(
        select(func.max(ProgrammeStructure.version)).where(ProgrammeStructure.programme_id == programme_id, ProgrammeStructure.name == name)
    )).scalar_one() or 0) + 1


async def create_structure(db: AsyncSession, actor, programme_id, name: str, terms: list[dict]) -> ProgrammeStructure:
    name = (name or "").strip()
    if not name:
        raise HTTPException(422, "A structure name is required.")
    prog = await db.get(Program, programme_id)
    if not prog or not prog.is_active:
        raise HTTPException(404, "Active programme not found.")
    errs = validate_terms(terms)
    if errs:
        raise HTTPException(422, " ".join(errs))
    s = ProgrammeStructure(programme_id=programme_id, name=name, version=await _next_version(db, programme_id, name), status="draft", created_by=actor.id)
    db.add(s)
    await db.flush()
    db.add_all(_term_rows(s.id, terms))
    await db.flush()
    audit(db, actor, "structure.create", "programme_structure", s.id, new={"programme_id": programme_id, "name": name, "version": s.version, "terms": len(terms)})
    return s


async def replace_terms(db: AsyncSession, actor, structure_id, terms: list[dict]) -> ProgrammeStructure:
    s = await get(db, structure_id, lock=True)
    if s.status != "draft":
        raise HTTPException(409, "Only a draft structure can be edited. Clone it into a new version instead.")
    errs = validate_terms(terms)
    if errs:
        raise HTTPException(422, " ".join(errs))
    for t in await terms_of(db, s.id):
        await db.delete(t)
    await db.flush()
    db.add_all(_term_rows(s.id, terms))
    await db.flush()
    audit(db, actor, "structure.edit_terms", "programme_structure", s.id, new={"terms": len(terms)})
    return s


async def activate(db: AsyncSession, actor, structure_id) -> ProgrammeStructure:
    s = await get(db, structure_id, lock=True)
    if s.status != "draft":
        raise HTTPException(409, "Only a draft structure can be activated.")
    terms = await terms_of(db, s.id)
    errs = validate_terms([{
        "sequence_no": t.sequence_no, "year_no": t.year_no, "term_in_year": t.term_in_year, "label": t.label,
        "duration_months": t.duration_months, "is_final": t.is_final} for t in terms])
    if errs:
        raise HTTPException(422, " ".join(errs))
    prog = await db.get(Program, s.programme_id)
    if not prog or not prog.is_active:
        raise HTTPException(409, "The programme is not active.")
    # Retire the previous active version of the same family first (the unique index allows one active per programme+name).
    prev = (await db.execute(select(ProgrammeStructure).where(
        ProgrammeStructure.programme_id == s.programme_id, ProgrammeStructure.name == s.name, ProgrammeStructure.status == "active"
    ).with_for_update())).scalar_one_or_none()
    if prev:
        prev.status = "retired"
        await db.flush()
        audit(db, actor, "structure.retire", "programme_structure", prev.id, old={"status": "active"}, new={"status": "retired", "reason": "superseded"})
    s.status, s.activated_at = "active", now()
    await db.flush()
    audit(db, actor, "structure.activate", "programme_structure", s.id, new={"version": s.version, "supersedes": str(prev.id) if prev else None})
    return s


async def retire(db: AsyncSession, actor, structure_id) -> ProgrammeStructure:
    s = await get(db, structure_id, lock=True)
    if s.status == "retired":
        return s
    in_use = (await db.execute(select(func.count()).select_from(StudentProfile).where(StudentProfile.structure_id == s.id))).scalar_one()
    s.status = "retired"
    await db.flush()
    audit(db, actor, "structure.retire", "programme_structure", s.id, new={"status": "retired", "bound_students": in_use})
    return s


async def clone(db: AsyncSession, actor, structure_id) -> ProgrammeStructure:
    src = await get(db, structure_id)
    terms = [{
        "sequence_no": t.sequence_no, "year_no": t.year_no, "term_in_year": t.term_in_year, "label": t.label,
        "duration_months": t.duration_months, "is_final": t.is_final} for t in await terms_of(db, src.id)]
    s = ProgrammeStructure(programme_id=src.programme_id, name=src.name, version=await _next_version(db, src.programme_id, src.name), status="draft", created_by=actor.id)
    db.add(s)
    await db.flush()
    db.add_all(_term_rows(s.id, terms))
    await db.flush()
    audit(db, actor, "structure.clone", "programme_structure", s.id, new={"from": src.id, "version": s.version})
    return s


async def rename_term_label(db: AsyncSession, actor, term_id, label: Optional[str]) -> ProgrammeTerm:
    """The one edit allowed on a non-draft structure (the database allows label-only updates)."""
    label = (label or "").strip()
    if not label or len(label) > 100:
        raise HTTPException(422, "A label (max 100 characters) is required.")
    t = await db.get(ProgrammeTerm, term_id)
    if not t:
        raise HTTPException(404, "Term not found.")
    old = t.label
    t.label = label
    await db.flush()
    audit(db, actor, "structure.rename_term", "programme_term", t.id, old={"label": old}, new={"label": label})
    return t
