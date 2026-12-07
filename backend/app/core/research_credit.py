"""Research credits (BUSINESS_LOGIC.md BH). A research course is Course Type "Research Course" with Credit Type "non-credit"."""
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.course import CourseOffering
from app.models.enrollment import StudentEnrollment
from app.models.grading import GradeEntry
from app.models.sap import ProgrammeTerm, StudentProgression
from app.models.user import Program, User


def is_research(course) -> bool:
    return course.category == "research" and course.credit_type == "non_credit"


def student_chooses(offering, course) -> bool:
    """Thesis Evaluation (the External Examiner strategy) keeps its own credits; it still counts towards the total."""
    return is_research(course) and offering.research_assignment_type != "external_examiner"


async def status(db: AsyncSession, student_id, semester_id=None) -> dict:
    """total (None = not set for the programme), taken (all semesters, US left out), remaining, is_final."""
    total = await db.scalar(select(Program.research_credits).join(User, User.program_id == Program.id).where(User.id == student_id))
    rows = (await db.execute(
        select(StudentEnrollment).options(selectinload(StudentEnrollment.offering).selectinload(CourseOffering.course))
        .where(StudentEnrollment.student_id == student_id, StudentEnrollment.status.in_(("pending", "approved")))
    )).scalars().all()
    rows = [e for e in rows if is_research(e.offering.course)]
    grades = (await db.execute(select(GradeEntry.enrollment_id, GradeEntry.grade_letter)
                               .where(GradeEntry.enrollment_id.in_([e.id for e in rows])))).all()
    failed = {i for i, g in grades if g == "US"} - {i for i, g in grades if g == "S"}
    taken = sum(e.credit_hours for e in rows if e.id not in failed)
    # Only SAP knows which semester is the final one; a student it can not place is never treated as final.
    is_final = bool(semester_id and await db.scalar(
        select(ProgrammeTerm.is_final).join(StudentProgression, StudentProgression.term_id == ProgrammeTerm.id)
        .where(StudentProgression.student_id == student_id, StudentProgression.ams_semester_id == semester_id)
        .order_by(StudentProgression.created_at.desc()).limit(1)))
    return {"total": total, "taken": taken, "remaining": max(total - taken, 0) if total else None, "is_final": is_final}
