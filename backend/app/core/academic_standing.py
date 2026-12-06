"""Academic standing - the AVFU F-grade progression rule (AMS-SAP integration). AMS OWNS this calculation; SAP and the registration gate only read it.

Confirmed AVFU policy
  * An F grade is awarded for a failure on marks AND for an unauthorised absence; BOTH count equally. Only the grade letter "F" counts - authorised absence
    ("AB"), "I", "US", "S" and every passing grade never do.
  * First semester of the programme: at most 3 F grades; second semester onwards: at most 2. More than that means REPEATING the same semester with the next batch;
    within the limit the student may apply for admission to the next semester.
  * Applies to Master's (PG) and PhD programmes only. UG is out of scope: it gets `not_applicable` and is never blocked by this rule.

The standing is calculated from the LATEST PUBLISHED version of the student's semester result (`ams_student_semester_result_versions`), never from an unpublished
compile, so an unpublished or half-revised result can not decide anything. While a revised result is being recompiled the previous published version stays in force
until the new one is published. The existing "withheld" (WH) rule is untouched: a withheld result still has a standing (it is reported alongside).

`ams_semester_id` is the AMS semester the student's SAP progression row covers and `term_sequence_no` is that row's SAP term number (1 = first semester); the CALLER
supplies both (SAP owns the term structure), so this module never guesses a mapping."""
from dataclasses import dataclass
from typing import Optional
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.grading import StudentSemesterResultVersion
from app.models.user import Program, User

IN_SCOPE_LEVELS = ("PG", "PhD")            # explicit programme scope: UG is NOT covered by this rule
FIRST_SEMESTER_LIMIT = 3
LATER_SEMESTER_LIMIT = 2
F_GRADE = "F"

PROCEED, REPEAT, UNAVAILABLE, NOT_APPLICABLE = "proceed", "repeat", "unavailable", "not_applicable"


def in_scope(level: Optional[str]) -> bool:
    return level in IN_SCOPE_LEVELS


def limit_for(term_sequence_no: int) -> int:
    return FIRST_SEMESTER_LIMIT if term_sequence_no == 1 else LATER_SEMESTER_LIMIT


def count_f(lines) -> int:
    """Course lines graded exactly "F" (the letter, not "any failure": AB / I / US / S never count)."""
    return sum(1 for ln in (lines or []) if (ln or {}).get("grade_letter") == F_GRADE)


@dataclass
class Standing:
    state: str                                   # proceed | repeat | unavailable | not_applicable
    reason: Optional[str] = None                 # why unavailable / not_applicable
    f_count: Optional[int] = None
    limit: Optional[int] = None
    term_sequence_no: Optional[int] = None
    ams_semester_id: Optional[UUID] = None
    result_id: Optional[UUID] = None
    result_version_id: Optional[UUID] = None
    result_version: Optional[int] = None
    published_at: Optional[object] = None
    withheld: Optional[bool] = None

    @property
    def blocks_progression(self) -> bool:
        """True when this standing must NOT let the student proceed (repeat, or the standing can not be established). `not_applicable` (UG) never blocks."""
        return self.state in (REPEAT, UNAVAILABLE)

    def as_dict(self) -> dict:
        return {
            "state": self.state, "reason": self.reason, "f_count": self.f_count, "limit": self.limit, "term_sequence_no": self.term_sequence_no,
            "ams_semester_id": str(self.ams_semester_id) if self.ams_semester_id else None, "result_id": str(self.result_id) if self.result_id else None,
            "result_version_id": str(self.result_version_id) if self.result_version_id else None, "result_version": self.result_version,
            "published_at": self.published_at.isoformat() if self.published_at else None, "withheld": self.withheld,
        }


async def programme_level(db: AsyncSession, student_id) -> Optional[str]:
    return (await db.execute(select(Program.level).join(User, User.program_id == Program.id).where(User.id == student_id))).scalar_one_or_none()


async def latest_published_version(db: AsyncSession, student_id, semester_id) -> Optional[StudentSemesterResultVersion]:
    return (await db.execute(
        select(StudentSemesterResultVersion)
        .where(StudentSemesterResultVersion.student_id == student_id, StudentSemesterResultVersion.semester_id == semester_id)
        .order_by(StudentSemesterResultVersion.published_at.desc(), StudentSemesterResultVersion.version.desc()).limit(1)
    )).scalar_one_or_none()


async def compute_standing(db: AsyncSession, student_id, ams_semester_id, term_sequence_no: Optional[int], *, level: Optional[str] = None) -> Standing:
    """The student's standing for the semester they have just completed. Fails closed: whatever can not be established is `unavailable`, never `proceed`."""
    level = level if level is not None else await programme_level(db, student_id)
    if not in_scope(level):
        return Standing(NOT_APPLICABLE, reason="programme_level_not_in_scope", ams_semester_id=ams_semester_id, term_sequence_no=term_sequence_no)
    if ams_semester_id is None:
        return Standing(UNAVAILABLE, reason="semester_not_mapped", term_sequence_no=term_sequence_no)
    if not term_sequence_no or term_sequence_no < 1:
        return Standing(UNAVAILABLE, reason="term_unknown", ams_semester_id=ams_semester_id)
    v = await latest_published_version(db, student_id, ams_semester_id)
    if v is None:
        return Standing(UNAVAILABLE, reason="no_published_result", term_sequence_no=term_sequence_no, ams_semester_id=ams_semester_id, limit=limit_for(term_sequence_no))
    f = count_f(v.lines)
    limit = limit_for(term_sequence_no)
    return Standing(PROCEED if f <= limit else REPEAT, f_count=f, limit=limit, term_sequence_no=term_sequence_no, ams_semester_id=ams_semester_id, result_id=v.result_id,
                    result_version_id=v.id, result_version=v.version, published_at=v.published_at, withheld=bool(v.withheld))


async def standings_for_semester(db: AsyncSession, student_ids: list, semester_id) -> dict:
    """Read-only: the standing of each student whose SAP progression row covers `semester_id` (used by the Controller of Examination's list). Students SAP does not map
    to this semester are simply absent. Never raises: if the SAP columns are not migrated yet the answer is an empty dict."""
    if not student_ids:
        return {}
    try:
        async with db.begin_nested():
            rows = (await db.execute(text(
                "SELECT DISTINCT ON (p.student_id) p.student_id, t.sequence_no FROM ams_sap_student_progression p JOIN ams_sap_programme_terms t ON t.id = p.term_id "
                "WHERE p.ams_semester_id = :sem AND p.student_id = ANY(:ids) ORDER BY p.student_id, p.effective_from DESC"), {"sem": semester_id, "ids": list(student_ids)})).all()
    except Exception:  # noqa: BLE001 - SAP integration columns not migrated: no mapping information
        return {}
    out = {}
    for sid, seq in rows:
        out[sid] = await compute_standing(db, sid, semester_id, seq)
    return out
