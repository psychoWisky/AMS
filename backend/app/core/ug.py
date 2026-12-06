"""UG workflow helpers: professional-year assignment, automatic enrolment, peer designation, audit and notifications. UG offerings are recognised ONLY by
`CourseOffering.professional_year IS NOT NULL`; UG students by `Program.level == 'UG'`. Nothing here touches the PG/PhD semester model or SAP."""
import uuid
from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import ug_calc
from app.core.dependencies import student_user_clause
from app.models.academic import AcademicCalendar
from app.models.audit import AuditLog, Notification
from app.models.course import CourseOffering, OfferingFaculty
from app.models.enrollment import StudentEnrollment
from app.models.ug import UgEntryOutcome, UgYearAssignment
from app.models.user import Program, User

UG_SESSION_TYPE = "ug"     # `Semester.sem_type` of the per-calendar UG session container row (never a PG/PhD semester)
UG_SELF_REGISTRATION_MESSAGE = "UG courses are allocated to your professional year automatically; there is no course registration for UG students."


def is_ug_offering(offering) -> bool:
    return bool(offering is not None and offering.professional_year is not None)


def audit(db: AsyncSession, user: Optional[User], action: str, entity_type: str, entity_id, new_value: dict, old_value: Optional[dict] = None) -> None:
    db.add(AuditLog(user_id=user.id if user else None, action=action, entity_type=entity_type, entity_id=str(entity_id),
                    role_context=(user.active_role.value if user and getattr(user, "active_role", None) else None), old_value=old_value, new_value=new_value))


def notify(db: AsyncSession, user_id: Optional[UUID], title: str, message: str, entity_type: str, entity_id) -> None:
    if user_id:
        db.add(Notification(user_id=user_id, type="workflow", title=title, message=message, entity_type=entity_type, entity_id=str(entity_id)))


async def designate_peer(db: AsyncSession, offering_id: UUID, creator_id: UUID) -> Optional[UUID]:
    """PEER APPROVAL POLICY (isolated - AVFU has not fixed the rule for several other teachers): ONE designated peer per gradesheet = the offering's Leader when the
    creator is not the Leader, else the earliest-assigned other active teacher. None when the course has no other active teacher. Changing the policy means changing
    only this function."""
    rows = (await db.execute(
        select(OfferingFaculty.faculty_id).join(User, User.id == OfferingFaculty.faculty_id)
        .where(OfferingFaculty.offering_id == offering_id, OfferingFaculty.faculty_id != creator_id, User.is_active == True)  # noqa: E712
        .order_by((OfferingFaculty.role != "primary"), OfferingFaculty.assigned_at, OfferingFaculty.faculty_id))).scalars().all()
    return rows[0] if rows else None


async def student_level(db: AsyncSession, student_id: UUID) -> Optional[str]:
    return (await db.execute(select(Program.level).join(User, User.program_id == Program.id).where(User.id == student_id))).scalar_one_or_none()


async def current_year(db: AsyncSession, student_id: UUID) -> Optional[int]:
    return (await db.execute(select(UgYearAssignment.professional_year).where(UgYearAssignment.student_id == student_id))).scalar_one_or_none()


def _eligible_students(offering: CourseOffering):
    return (select(User.id).join(UgYearAssignment, UgYearAssignment.student_id == User.id)
            .where(User.program_id == offering.ug_program_id, User.is_active == True, student_user_clause(),   # noqa: E712
                   UgYearAssignment.professional_year == offering.professional_year))


async def _insert_enrolments(db: AsyncSession, offering_id: UUID, student_ids: list, actor_id: Optional[UUID]) -> int:
    if not student_ids:
        return 0
    now = func.now()
    rows = [{"student_id": sid, "offering_id": offering_id, "status": "approved", "enrolled_at": now, "processed_by": actor_id, "processed_at": now, "remarks": "UG automatic enrolment"}
            for sid in student_ids]
    t = StudentEnrollment.__table__
    for r in rows:
        r["id"] = uuid.uuid4()
    created = (await db.execute(pg_insert(t).values(rows).on_conflict_do_nothing(constraint="uq_enrollment").returning(t.c.student_id))).all()
    return len(created)


async def sync_offering(db: AsyncSession, offering: CourseOffering, actor_id: Optional[UUID]) -> dict:
    """Enrol every eligible student (active UG student of the offering's programme whose CURRENT professional year equals the offering's) into a UG offering.
    Idempotent (`uq_enrollment`), never removes or changes an existing enrolment, ignores `max_enrollment`."""
    if not is_ug_offering(offering):
        raise HTTPException(400, "Only a UG offering enrols students automatically.")
    ids = list((await db.execute(_eligible_students(offering))).scalars().all())
    created = await _insert_enrolments(db, offering.id, ids, actor_id)
    return {"eligible": len(ids), "enrolled_now": created, "already_enrolled": len(ids) - created}


async def sync_student(db: AsyncSession, student_id: UUID, actor_id: Optional[UUID]) -> int:
    """After a professional-year assignment: enrol the student into the PUBLISHED UG offerings of their programme and year in an ACTIVE calendar."""
    student = await db.get(User, student_id)
    year = await current_year(db, student_id)
    if not student or not student.program_id or year is None:
        return 0
    offerings = (await db.execute(
        select(CourseOffering).join(AcademicCalendar, AcademicCalendar.id == CourseOffering.calendar_id)
        .where(CourseOffering.ug_program_id == student.program_id, CourseOffering.professional_year == year, CourseOffering.status == "published", AcademicCalendar.status == "active"))).scalars().all()
    return sum([await _insert_enrolments(db, o.id, [student_id], actor_id) for o in offerings])


# ── UG gradesheet entry calculation (marks live in GradeEntryMark; the calculation is app.core.ug_calc) ──────────────────────────────────────────────────────────────

def entry_marks(sheet, entry) -> dict:
    by_id = {c.id: c.code for c in sheet.components}
    marks = {code: None for code in by_id.values()}
    for m in entry.marks:
        if m.component_id in by_id:
            marks[by_id[m.component_id]] = m.marks
    return marks


def practical_maxima(sheet) -> dict:
    return {c.code: c.max_marks for c in sheet.components if c.code in ug_calc.PRACTICAL_CODES}


def compute_entry(sheet, entry) -> dict:
    return ug_calc.compute_course(entry_marks(sheet, entry), practical_maxima(sheet))


async def upsert_outcome(db: AsyncSession, sheet, entry, entered_by: Optional[UUID]) -> Optional[UgEntryOutcome]:
    """Store the course outcome of one entry once all seven marks exist; None (and any stale outcome removed) otherwise."""
    out = compute_entry(sheet, entry)
    existing = await db.get(UgEntryOutcome, entry.id)
    if out["course_pass"] is None:
        if existing:
            await db.delete(existing)
        return None
    vals = dict(internal_20=out["internal_20"], practical_40=out["practical_40"], theory_papers_40=out["theory_papers_40"], theory_60=out["theory_60"], total_100=out["total_100"],
                practical_pass=out["practical_pass"], theory_pass=out["theory_pass"], course_pass=out["course_pass"], entered_by=entered_by, computed_at=datetime.now(timezone.utc))
    if existing:
        for k, v in vals.items():
            setattr(existing, k, v)
        return existing
    row = UgEntryOutcome(entry_id=entry.id, **vals)
    db.add(row)
    return row


_STAGE_TITLE = {
    "instructor": ("Gradesheet awaiting your peer approval", "A UG gradesheet awaits your approval; it is forwarded to the HOD automatically after 24 hours."),
    "hod": ("UG gradesheet awaiting HOD approval", "A UG internal / practical gradesheet awaits your approval."),
    "incharge": ("UG gradesheet awaiting Incharge Academic Cell approval", "A UG internal / practical gradesheet awaits your approval."),
    "coe": ("UG gradesheet awaiting external theory marks", "The internal / practical gradesheet is approved: enter Theory Paper 1 and 2 and finalise."),
}


async def notify_current_stage(db: AsyncSession, sheet, cycle) -> None:
    """In-app notification of whoever must act next on a UG gradesheet (or of the creating teacher once it is finalised). Notifications are a convenience only: the
    authoritative state is the stage rows, and the inboxes list the same work."""
    from app.models.user import UserRole, UserRoleAssignment
    pending = [s for s in cycle.stages if s.status == "pending"]
    if not pending:
        notify(db, sheet.created_by, "UG gradesheet finalised", "The UG gradesheet has been finalised by the Controller of Examination.", "grade_sheet", sheet.id)
        return
    cur = min(pending, key=lambda s: s.sequence)
    title, message = _STAGE_TITLE[cur.stage_type]
    offering = await db.get(CourseOffering, sheet.offering_id)
    if cur.stage_type == "instructor":
        recipients = [cur.assigned_user_id]
    else:
        q = select(UserRoleAssignment.user_id).join(User, User.id == UserRoleAssignment.user_id).where(User.is_active == True)   # noqa: E712
        if cur.stage_type == "hod":
            q = q.where(UserRoleAssignment.role == UserRole.HOD, UserRoleAssignment.department_id == offering.department_id)
        elif cur.stage_type == "incharge":
            faculty = (await db.execute(select(Program.faculty).where(Program.id == offering.ug_program_id))).scalar_one_or_none()
            role = {"Veterinary": UserRole.INCHARGE_ACADEMIC_CELL_UG_VETERINARY, "Fishery": UserRole.INCHARGE_ACADEMIC_CELL_UG_FISHERY}.get(faculty)
            if role is None:
                return
            q = q.where(UserRoleAssignment.role == role)
        else:
            q = q.where(UserRoleAssignment.role == UserRole.CONTROLLER_OF_EXAMINATION)
        recipients = list((await db.execute(q.distinct())).scalars().all())
    for uid in recipients:
        notify(db, uid, title, message, "grade_sheet", sheet.id)
