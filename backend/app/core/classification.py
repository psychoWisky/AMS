"""Major/Minor/Supporting discipline validation (approved business rules) —
shared by PPW (`app/api/v1/endpoints/ppw.py`) and Course Registration
(`app/api/v1/endpoints/enrollment.py`). Each feature keeps its own
independent selection storage (`PpwCourse` vs `StudentEnrollment` +
`CourseOffering`) — this module holds ONLY the pure department/course-identity
comparison rules, which are identical for both, so they are never
independently re-implemented (and therefore never able to silently drift
apart) in two places.

Approved rules (confirmed, not assumptions):
- Major: selection's department must equal the student's own department.
- Minor: selection's department must differ from the student's own
  department; every Minor selection for the same PPW/registration must
  belong to the SAME department (the first Minor selection establishes the
  Minor Discipline; every later one must match it). **No count limit** — a
  student may select any number of Minor courses (expanded-selection task,
  this revision; was never count-limited to begin with).
- Supporting: **no count limit** (expanded-selection task, this revision —
  supersedes the original "at most two" cap). Any selection whose department
  IS LPM (`Department.code == "LPM"`) is always allowed, regardless of the
  student's Major/Minor department (LPM is the unconditionally-permitted
  slot). Any selection whose department is NOT LPM must differ from both the
  student's Major and Minor department.
  The earlier "at least one Supporting selection must be from LPM" rule has been
  REMOVED (AVFU decision): choosing suitable Supporting courses is the
  student's and the faculty's responsibility, not an AMS rule. LPM stays only
  as the exemption above; nothing requires it. Disciplines (Major / Minor /
  Supporting) are entered by the student, never derived from the selected
  courses, so nothing else depended on that rule.
- Minor/Supporting mutual exclusion (AVFU-confirmed, this revision): the SAME
  underlying `Course.id` may never be selected as both Minor and Supporting
  for the same student+PPW or student+semester — compared by `Course.id`
  (via each selection's `CourseOffering.course_id` for Course Registration,
  or `PpwCourse.course_id` directly for PPW), never by `CourseOffering.id`/
  offering id, department, or course code/title. Two different offerings (or
  sections) of the identical course are still the same course for this rule.
- Research/Seminar/Compulsory: unchanged — no department restriction is
  documented anywhere in this repository's business logic, so none is
  invented here.

Nothing here hard-codes which LPM (or any other) courses are designated; that is
communicated to students offline.
"""
from typing import Optional, Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import Department
# Reused, not duplicated — PPW's existing controlled vocabulary already
# covers exactly the six classifications this task's business rules apply
# to; Course Registration's new classification field (see enrollment.py)
# uses this same tuple rather than inventing a second, parallel one.
from app.models.ppw import PPW_CLASSIFICATIONS, PPW_CLASSIFICATION_LABELS  # noqa: F401

# Departments whose courses may be taken as Supporting even by their own Major/Minor students (LPM = Veterinary, FEES = Fishery).
SUPPORTING_EXEMPT_DEPARTMENT_CODES = ("LPM", "FEES")


class ClassificationError(Exception):
    """Raised for any Major/Minor/Supporting department-rule violation.
    Callers (PPW, Course Registration) catch this and convert it to an
    HTTP 400 with the message as-is, mirroring the existing
    `_EnrollmentDecisionError` pattern already used in enrollment.py."""


async def get_supporting_exempt_department_ids(db: AsyncSession) -> set[UUID]:
    """Resolve the Supporting-exempt departments (LPM, FEES) by `code`, never by name (names can be
    edited by an admin; `code` is the stable identifier) and never by a
    hard-coded UUID (per explicit instruction — this must keep working
    correctly even if the department were recreated with a new id)."""
    result = await db.execute(select(Department.id).where(Department.code.in_(SUPPORTING_EXEMPT_DEPARTMENT_CODES)))
    return set(result.scalars().all())


def validate_major(course_department_id: Optional[UUID], student_department_id: Optional[UUID]) -> None:
    if not student_department_id:
        raise ClassificationError("Your department is not configured; contact administration.")
    if not course_department_id or course_department_id != student_department_id:
        raise ClassificationError("A Major selection must be from your own department.")


def validate_minor(
    course_department_id: Optional[UUID],
    student_department_id: Optional[UUID],
    existing_minor_department_id: Optional[UUID],
) -> None:
    if not course_department_id:
        raise ClassificationError("This course has no department and cannot be selected as Minor.")
    if course_department_id == student_department_id:
        raise ClassificationError("A Minor selection must be from a department other than your own.")
    if existing_minor_department_id and course_department_id != existing_minor_department_id:
        raise ClassificationError(
            "All Minor selections must be from the same department as your existing Minor selection."
        )


def validate_supporting(
    course_department_id: Optional[UUID],
    exempt_department_ids: set[UUID],
    major_department_id: Optional[UUID],
    minor_department_id: Optional[UUID],
) -> None:
    """Per-selection department check ONLY — no count limit and no "must include
    LPM" rule (removed). Called on every individual Supporting add, in both PPW
    and Course Registration."""
    if not course_department_id:
        raise ClassificationError("This course has no department and cannot be selected as Supporting.")

    if course_department_id not in exempt_department_ids:
        if major_department_id and course_department_id == major_department_id:
            raise ClassificationError("A Supporting course cannot be from your Major department.")
        if minor_department_id and course_department_id == minor_department_id:
            raise ClassificationError("A Supporting course cannot be from your Minor department.")


def validate_minor_supporting_exclusion(
    course_id: UUID,
    classification: str,
    existing_minor_course_ids: Sequence[UUID],
    existing_supporting_course_ids: Sequence[UUID],
) -> None:
    """AVFU-confirmed rule (this revision): the SAME underlying `Course.id`
    may never be classified as both Minor and Supporting for the same
    PPW/registration — compared by `Course.id` specifically (never
    `CourseOffering.id`, department, or course code/title), so two different
    offerings/sections of the identical course are still caught. Callers
    pass the course ids of every EXISTING Minor/Supporting selection
    (PPW: `PpwCourse.course_id`; Course Registration:
    `CourseOffering.course_id` via each `StudentEnrollment.offering_id`) —
    including, for Course Registration's batch endpoint, any already-
    processed selection from earlier in the SAME request, so a single batch
    containing the same course as both classifications is rejected too."""
    if classification == "minor" and course_id in existing_supporting_course_ids:
        raise ClassificationError(
            "This course is already selected as a Supporting course and cannot also be selected as Minor."
        )
    if classification == "supporting" and course_id in existing_minor_course_ids:
        raise ClassificationError(
            "This course is already selected as a Minor course and cannot also be selected as Supporting."
        )
