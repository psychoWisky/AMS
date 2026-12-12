"""Shared helpers for student semester results (used by grading.py's GPA endpoint
and results.py).

CGPA sequencing (ASSUMPTION — AVFU has not defined semester numbering): a
student's semester results are ordered by their semester's start date (then
creation time). The earliest such result is the "first semester" — GPA only, no
CGPA; every later one shows CGPA = average of the semester GPAs from the first
up to and including it. Only PUBLISHED results (plus, for a CoE preview, the
result being viewed) take part, so an unpublished result never leaks into a
student's CGPA.
"""
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.grading_calc import compute_cgpa, format_gpa
from app.models.academic import Semester
from app.models.grading import StudentSemesterResult


async def ordered_results(db: AsyncSession, student_id: UUID, *, include_result_id: Optional[UUID] = None) -> list[StudentSemesterResult]:
    cond = StudentSemesterResult.status == "published"
    if include_result_id is not None:
        cond = or_(cond, StudentSemesterResult.id == include_result_id)
    rows = await db.execute(
        select(StudentSemesterResult)
        .join(Semester, Semester.id == StudentSemesterResult.semester_id)
        .where(StudentSemesterResult.student_id == student_id, cond)
        .order_by(Semester.start_date, Semester.created_at, StudentSemesterResult.created_at)
    )
    results = list(rows.scalars().all())
    # A semester the student REPEATED (a SAP repeat placement that has been readmitted) is superseded by the repeated attempt once that attempt has a PUBLISHED result:
    # the earlier failed result stays in the history list, but its grades no longer take part in CGPA (the grades of the repeated semester do).
    superseded = await _superseded_semester_ids(db, student_id)
    for r in results:
        r.superseded_by_repeat = r.semester_id in superseded
    return results


async def _superseded_semester_ids(db: AsyncSession, student_id: UUID) -> set:
    """Read-only look at SAP's repeat placements. A savepoint makes this safe even if the SAP tables are not migrated yet (then nothing is superseded)."""
    try:
        async with db.begin_nested():
            rows = await db.execute(text(
                "SELECT p.failed_ams_semester_id FROM ams_sap_repeat_placements p WHERE p.student_id = :s AND p.status = 'readmitted' AND p.failed_ams_semester_id IS NOT NULL "
                "AND EXISTS (SELECT 1 FROM ams_student_semester_results r WHERE r.student_id = p.student_id AND r.semester_id = p.readmission_ams_semester_id AND r.status = 'published')"),
                {"s": student_id})
            return {row[0] for row in rows}
    except Exception:  # noqa: BLE001
        return set()


def _is_superseded(r) -> bool:
    return bool(getattr(r, "superseded_by_repeat", False))


def cgpa_for(results: list[StudentSemesterResult], result_id: UUID) -> Optional[Decimal]:
    """CGPA of `result_id` within an already-ordered list; None for the first semester."""
    ids = [r.id for r in results]
    if result_id not in ids:
        return None
    if _is_superseded(results[ids.index(result_id)]):
        return None                       # the failed attempt of a repeated semester has no CGPA of its own
    upto = [r for r in results[: ids.index(result_id) + 1] if not _is_superseded(r)]
    return compute_cgpa([r.gpa for r in upto])


# BUSINESS_LOGIC.md AZ — a student with any course still AB / F / I / US (waiting for a Make-up or Repeat gradesheet) has no GPA/CGPA: "WH" (withheld)
# until every course is cleared; the CoE then recompiles and the numbers appear.
OUTSTANDING_GRADES = ("AB", "F", "I", "US", "P")
WITHHELD = "WH"


def is_withheld(r: StudentSemesterResult) -> bool:
    return any(c.grade_letter in OUTSTANDING_GRADES for c in r.courses)


def gpa_text(r: StudentSemesterResult) -> Optional[str]:
    return WITHHELD if is_withheld(r) else format_gpa(r.gpa)


def cgpa_text(results: list[StudentSemesterResult], result_id: UUID) -> Optional[str]:
    ids = [r.id for r in results]
    if result_id in ids and any(is_withheld(r) for r in results[: ids.index(result_id) + 1] if not _is_superseded(r)):
        return WITHHELD
    return format_gpa(cgpa_for(results, result_id))
