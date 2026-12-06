"""SAP Administrator: AMS-SAP academic progression integration - AMS-semester mapping, readiness, repeat students, standing drift.

Every route requires a SAP-scoped SAP Administrator session. Nothing here is reachable from AMS or by a SAP student."""
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.academic_standing import compute_standing
from app.core.dependencies import require_sap_admin
from app.core.sap import mapping, progression, repeat
from app.core.sap.common import sap_txn
from app.db.base import get_db
from app.models.enrollment import CourseRegistration
from app.models.sap import AdmissionStandingCheck, AdmissionWindow, ProgrammeTerm, SemesterAdmission, StudentProfile
from app.models.user import User

router = APIRouter(prefix="/sap/admin", tags=["SAP Admin - academic integration"])


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MapBody(_In):
    ams_semester_id: UUID
    reason: str = Field(min_length=1, max_length=2000)


class PlaceBody(_In):
    target_batch_id: UUID
    remark: str = Field(min_length=1, max_length=2000)


class CancelBody(_In):
    remark: str = Field(min_length=1, max_length=2000)


# ── readiness and AMS-semester mapping ───────────────────────────────────────────────────────────────────────────────────────────────────────────────

@router.get("/integration/readiness")
async def integration_readiness(db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Unresolved mappings, to check BEFORE SAP_STANDING_ENFORCED / SAP_REGISTRATION_GATE_ENABLED are switched on. Read-only."""
    return await mapping.readiness(db)


@router.get("/integration/mapping")
async def integration_mapping(programme_id: Optional[UUID] = None, batch_id: Optional[UUID] = None, q: Optional[str] = None, only_unmapped: bool = False,
                              limit: int = Query(200, ge=1, le=500), offset: int = Query(0, ge=0), db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Master's / PhD students with a SAP position and whether it is mapped to an AMS semester (`only_unmapped` lists the ones that still need an administrator)."""
    return await mapping.mapping_list(db, programme_id=programme_id, batch_id=batch_id, q=q, only_unmapped=only_unmapped, limit=limit, offset=offset)


@router.get("/students/{student_id}/semester-mapping")
async def get_semester_mapping(student_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    return await mapping.mapping_detail(db, student_id)


@router.put("/students/{student_id}/semester-mapping")
async def put_semester_mapping(student_id: UUID, body: MapBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Map (or re-map) the AMS semester the student's current SAP position covers. Validated against the student's programme, academic year and term; never guessed."""
    async with sap_txn(db):
        row = await mapping.set_student_mapping(db, user, student_id, body.ams_semester_id, body.reason)
        await db.commit()
    return await mapping.mapping_detail(db, student_id)


# ── repeat students ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

@router.get("/repeat-students")
async def list_repeat_students(programme_id: Optional[UUID] = None, batch_id: Optional[UUID] = None, status: Optional[str] = None,
                               db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """`identified`: students over the F-grade limit with no placement yet (computed now from the latest published result). `placements`: every placement."""
    return {"identified": await repeat.identify(db, programme_id=programme_id, batch_id=batch_id), "placements": await repeat.list_placements(db, status)}


@router.get("/repeat-students/{student_id}/suggestions")
async def repeat_suggestions(student_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Candidate target batches (a suggestion only; the administrator decides)."""
    profile = await db.get(StudentProfile, student_id)
    cur = await progression.get_current(db, student_id)
    if profile is None or cur is None:
        return []
    return await repeat.suggest_batches(db, profile, cur.term_id)


@router.post("/repeat-students/{student_id}/place", status_code=201)
async def place_repeat_student(student_id: UUID, body: PlaceBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        p = await repeat.place(db, user, student_id, body.target_batch_id, body.remark)
        await db.commit()
    return {"id": str(p.id), "status": p.status, "window_id": str(p.window_id) if p.window_id else None}


@router.post("/repeat-placements/{placement_id}/cancel")
async def cancel_repeat_placement(placement_id: UUID, body: CancelBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    async with sap_txn(db):
        p = await repeat.cancel(db, user, placement_id, body.remark)
        await db.commit()
    return {"id": str(p.id), "status": p.status}


# ── standing history and drift ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

@router.get("/students/{student_id}/standing-checks")
async def student_standing_checks(student_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """Every academic-standing snapshot SAP relied on for this student (eligibility, application, confirmation, placement), newest first."""
    rows = (await db.execute(select(AdmissionStandingCheck).where(AdmissionStandingCheck.student_id == student_id).order_by(AdmissionStandingCheck.checked_at.desc()).limit(200))).scalars().all()
    return [{"id": str(c.id), "stage": c.stage, "basis": c.basis, "state": c.state, "allowed": c.allowed, "enforced": c.enforced, "reason": c.reason, "f_count": c.f_count,
             "f_limit": c.f_limit, "term_sequence_no": c.term_sequence_no, "result_version": c.result_version, "withheld": c.withheld,
             "window_id": str(c.window_id) if c.window_id else None, "admission_id": str(c.admission_id) if c.admission_id else None,
             "checked_at": c.checked_at.isoformat() if c.checked_at else None} for c in rows]


@router.get("/integration/standing-drift")
async def standing_drift(limit: int = Query(200, ge=1, le=500), db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_admin)):
    """CONFIRMED admissions whose academic standing, recalculated now from the latest published result of the semester the student came from, differs from the standing
    recorded when the admission was confirmed (e.g. a revised result). Information only: a confirmed admission is never reversed."""
    out = []
    rows = (await db.execute(
        select(SemesterAdmission, AdmissionStandingCheck)
        .join(AdmissionStandingCheck, (AdmissionStandingCheck.admission_id == SemesterAdmission.id) & (AdmissionStandingCheck.stage == "confirm") & (AdmissionStandingCheck.basis == "standing"))
        .where(SemesterAdmission.status == "completed", AdmissionStandingCheck.allowed.is_(True))
        .order_by(SemesterAdmission.confirmed_at.desc(), AdmissionStandingCheck.checked_at.desc()))).all()       # ALL confirmed admissions are compared; `limit` caps only the DRIFTED ones returned
    seen = set()
    for adm, chk in rows:
        if adm.id in seen:
            continue                      # several confirm attempts can exist (e.g. one sent to review first): only the one that LED to the confirmation counts
        seen.add(adm.id)
        now_standing = await compute_standing(db, adm.student_id, chk.ams_semester_id, chk.term_sequence_no)
        if now_standing.state != chk.state or now_standing.result_version != chk.result_version:
            u = await db.get(User, adm.student_id)
            w = await db.get(AdmissionWindow, adm.window_id)
            registered = bool(w is not None and w.ams_semester_id is not None and await db.scalar(
                select(CourseRegistration.id).where(CourseRegistration.student_id == adm.student_id, CourseRegistration.semester_id == w.ams_semester_id).limit(1)))
            out.append({"admission_id": str(adm.id), "student": u.full_name if u else None, "roll": u.student_roll if u else None, "at_confirmation": {"state": chk.state, "f_count": chk.f_count,
                        "result_version": chk.result_version}, "now": now_standing.as_dict(), "has_registration_for_admitted_semester": registered,
                        "action": "Information only: the confirmed admission, the student's progression and any registration are left as they are; an administrator decides what, if anything, to do."})
            if len(out) >= limit:
                break
    return out
