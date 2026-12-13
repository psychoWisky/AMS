"""UG workflow helpers: professional-year assignment, automatic enrolment, peer designation, audit and notifications. UG offerings are recognised ONLY by
`CourseOffering.professional_year IS NOT NULL`; UG students by `Program.level == 'UG'`. Nothing here touches the PG/PhD semester model or SAP."""
import uuid
from types import SimpleNamespace
from decimal import Decimal
from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import ug_calc, ug_rules
from app.core.config import settings
from app.core.dependencies import student_user_clause
from app.models.academic import AcademicCalendar
from app.models.audit import AuditLog, Notification
from app.models.course import Course, CourseOffering, OfferingFaculty
from app.models.enrollment import StudentEnrollment
from app.models.grading import GradeEntry, GradeSheet
from app.models.ug import UgEntryOutcome, UgModerationCommittee, UgModerationProposal, UgRepeatOverride, UgYearAssignment, UgYearResult, UgYearResultVersion
from app.models.user import Program, User

UG_SESSION_TYPE = "ug"     # `Semester.sem_type` of the per-calendar UG session container row (never a PG/PhD semester)
UG_SELF_REGISTRATION_MESSAGE = "UG courses are allocated to your professional year automatically; there is no course registration for UG students."


def is_ug_offering(offering) -> bool:
    return bool(offering is not None and offering.professional_year is not None)


def batch_results(cal_id, program_id, year: int, college_id) -> tuple:
    """The `UgYearResult` conditions of ONE college's batch: (academic year, programme, professional year) and the students of that college."""
    return (UgYearResult.calendar_id == cal_id, UgYearResult.program_id == program_id, UgYearResult.professional_year == year,
            UgYearResult.student_id.in_(select(User.id).where(User.college_id == college_id)))


async def result_publications(db: AsyncSession, *conditions) -> list:
    """[(result_id, published_at)] for every publication of the UG year results matching `conditions`: the current row and every kept version (a recompile
    resets the row to `compiled`, so earlier publications survive only in `ams_ug_year_result_versions`). Used by the mandatory-moderation transition rules."""
    cur = select(UgYearResult.id, UgYearResult.published_at).where(*conditions, UgYearResult.published_at.isnot(None))
    old = (select(UgYearResultVersion.result_id, UgYearResultVersion.published_at).join(UgYearResult, UgYearResult.id == UgYearResultVersion.result_id)
           .where(*conditions, UgYearResultVersion.published_at.isnot(None)))
    return [tuple(r) for r in (await db.execute(cur)).all()] + [tuple(r) for r in (await db.execute(old)).all()]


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


async def _calendar_key(db: AsyncSession, calendar_id: UUID) -> tuple:
    cal = await db.get(AcademicCalendar, calendar_id)
    return (cal.start_date, str(cal.id))


async def prior_scope(db: AsyncSession, student_ids: list, year: int, before: tuple) -> dict:
    """student_id -> 'all' (nothing owed from an earlier academic year, or the whole year is repeated) or the set of course ids the student repeats with this batch (P courses).
    Only attempts of calendars BEFORE `before` count. A student who already passed the year (and is still assigned to it) is owed nothing."""
    if not student_ids:
        return {}
    by_student = await load_attempts(db, student_ids, year)
    out = {}
    for sid in student_ids:
        earlier = [a for a in by_student.get(sid, []) if a["cal"] < before]
        out[sid] = ug_rules.enrolment_scope(ug_rules.evaluate_year(year, earlier)) if earlier else "all"
    return out


async def eligible_ids(db: AsyncSession, offering: CourseOffering, candidate_ids: Optional[list] = None) -> list:
    """The students to enrol into a UG offering: current professional year = the offering's, and - if they took this year in an earlier academic year - only what they still owe
    (the P courses; every course for a whole-year repeat)."""
    ids = candidate_ids if candidate_ids is not None else list((await db.execute(_eligible_students(offering))).scalars().all())
    scope = await prior_scope(db, ids, offering.professional_year, await _calendar_key(db, offering.calendar_id))
    out = [i for i in ids if scope[i] == "all" or offering.course_id in scope[i]]
    if settings.UG_REPEAT_LIMITS_ENFORCED and out:      # a student whose whole-year repeat limit is exhausted is never auto-placed into the repeat
        blocked = await repeat_blocked_many(db, out, offering.professional_year)
        out = [i for i in out if i not in blocked]
    return out


async def sync_offering(db: AsyncSession, offering: CourseOffering, actor_id: Optional[UUID]) -> dict:
    """Enrol every eligible student (active UG student of the offering's programme whose CURRENT professional year equals the offering's, and who owes this course) into a UG
    offering. Idempotent (`uq_enrollment`), never removes or changes an existing enrolment, ignores `max_enrollment`."""
    if not is_ug_offering(offering):
        raise HTTPException(400, "Only a UG offering enrols students automatically.")
    ids = await eligible_ids(db, offering)
    created = await _insert_enrolments(db, offering.id, ids, actor_id)
    return {"eligible": len(ids), "enrolled_now": created, "already_enrolled": len(ids) - created}


async def sync_student(db: AsyncSession, student_id: UUID, actor_id: Optional[UUID]) -> int:
    """After a professional-year assignment: enrol the student into the PUBLISHED UG offerings of their programme and year in an ACTIVE calendar (only what they owe, if they
    took the year before)."""
    student = await db.get(User, student_id)
    year = await current_year(db, student_id)
    if not student or not student.program_id or year is None:
        return 0
    offerings = (await db.execute(
        select(CourseOffering).join(AcademicCalendar, AcademicCalendar.id == CourseOffering.calendar_id)
        .where(CourseOffering.ug_program_id == student.program_id, CourseOffering.professional_year == year, CourseOffering.status == "published", AcademicCalendar.status == "active"))).scalars().all()
    n = 0
    for o in offerings:
        if await eligible_ids(db, o, [student_id]):
            n += await _insert_enrolments(db, o.id, [student_id], actor_id)
    return n


async def load_attempts(db: AsyncSession, student_ids: list, year: int) -> dict:
    """student_id -> every FINALISED UG course attempt of the student in professional year `year` (new, revised and make-up sheets alike, in every academic year), in the shape
    `ug_rules.evaluate_year` takes. Nothing is ever dropped: the history is the list."""
    if not student_ids:
        return {}
    rows = (await db.execute(
        select(GradeEntry, GradeSheet, UgEntryOutcome, CourseOffering, AcademicCalendar, Course.credit_type, Course.is_ncc)
        .join(GradeSheet, GradeSheet.id == GradeEntry.sheet_id).join(UgEntryOutcome, UgEntryOutcome.entry_id == GradeEntry.id)
        .join(CourseOffering, CourseOffering.id == GradeSheet.offering_id).join(AcademicCalendar, AcademicCalendar.id == CourseOffering.calendar_id)
        .join(Course, Course.id == CourseOffering.course_id)
        .where(GradeSheet.scheme == "ug", GradeSheet.status == "approved", GradeEntry.student_id.in_(student_ids), CourseOffering.professional_year == year)
        .options(selectinload(GradeEntry.marks), selectinload(GradeSheet.components))
        .order_by(GradeSheet.finalized_at.asc()))).all()
    out: dict = {}
    for e, sheet, o, off, cal, credit_type, is_ncc in rows:
        su = is_su_sheet(sheet)
        out.setdefault(e.student_id, []).append({
            "cal": (cal.start_date, str(cal.id)), "calendar_id": cal.id, "finalized": (sheet.finalized_at, str(sheet.id)), "course_id": off.course_id, "offering_id": off.id,
            "sheet_type": sheet.gradesheet_type, "status": o.status, "entry": e, "sheet": sheet, "outcome": o,
            "non_credit": su, "ncc": bool(su and is_ncc), "grace": None})
    await _apply_moderation(db, out)
    return out


# ── Moderation grace overlay (the ONE place grace reaches a result) ─────────────────────────────────────────────────────────────────────────────────────────────────

async def approved_grace(db: AsyncSession, offering_ids) -> dict:
    """(offering_id, college_id) -> the APPROVED (grace-bearing) moderation proposal of that offering for that college's committee (grace applies to its own college's students only)."""
    ids = list(offering_ids)
    if not ids:
        return {}
    rows = (await db.execute(select(UgModerationProposal, UgModerationCommittee.college_id).join(UgModerationCommittee, UgModerationCommittee.id == UgModerationProposal.committee_id)
                             .where(UgModerationProposal.offering_id.in_(ids), UgModerationProposal.status == "approved",
                                    UgModerationProposal.no_grace == False))).all()   # noqa: E712
    return {(p.offering_id, college_id): p for p, college_id in rows}


def graced_outcome(sheet, entry, proposal) -> Optional[dict]:
    """The outcome of an ORIGINAL (New) marks-based attempt with the approved grace applied BEFORE the pass decision (capped at the component maximum), or None when
    the attempt gets no grace: a non-credit (S / US) sheet, a Revised / Make-up sheet, an absent student, a P student, or an undecided entry. Pure: the stored marks
    and the stored outcome are never read for writing, so applying it any number of times gives the same result."""
    if sheet.gradesheet_type != "new" or is_su_sheet(sheet) or entry.is_absent:
        return None
    grace = {"theory": None, "practical": None}
    grace[proposal.component] = proposal.marks
    out = compute_entry(sheet, entry, grace)
    if out["status"] in ("pending", "P", "AB") or out["total_100"] is None:
        return None
    return out


async def _apply_moderation(db: AsyncSession, by_student: dict) -> None:
    props = await approved_grace(db, {a["offering_id"] for lst in by_student.values() for a in lst if a["sheet_type"] == "new" and not a["non_credit"]})
    if not props:
        return
    colleges = dict((await db.execute(select(User.id, User.college_id).where(User.id.in_(list(by_student))))).all())
    for sid, lst in by_student.items():
        for a in lst:
            p = props.get((a["offering_id"], colleges.get(sid)))
            out = graced_outcome(a["sheet"], a["entry"], p) if p and not a["non_credit"] else None
            if out is None:
                continue
            vals = outcome_values(out)
            a["outcome"] = SimpleNamespace(entry_id=a["entry"].id, **vals)
            a["status"] = vals["status"]
            a["grace"] = {"theory": out["grace_theory_applied"], "practical": out["grace_practical_applied"], "proposal_id": p.id}


# ── Whole-year repeat limits ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def year_states(db: AsyncSession, student_ids: list) -> dict:
    """student_id -> {professional year -> evaluate_year state} for years 1-4 (only from approved gradesheets: the single source of truth for repeat counting)."""
    out = {sid: {} for sid in student_ids}
    for y in ug_rules_years():
        att = await load_attempts(db, student_ids, y)
        for sid in student_ids:
            out[sid][y] = ug_rules.evaluate_year(y, att.get(sid, []))
    return out


def ug_rules_years():
    return (1, 2, 3, 4)


async def override_allowance(db: AsyncSession, student_ids: list) -> dict:
    """student_id -> {"year": {y: extra}, "lifecycle": extra, "rows": [...]} from the ACTIVE (not revoked) Super Admin overrides."""
    out = {sid: {"year": {}, "lifecycle": 0, "rows": []} for sid in student_ids}
    if not student_ids:
        return out
    for o in (await db.execute(select(UgRepeatOverride).where(UgRepeatOverride.student_id.in_(student_ids)).order_by(UgRepeatOverride.authorised_at))).scalars().all():
        out[o.student_id]["rows"].append(o)
        if o.revoked_at is None:
            if o.scope == "year":
                out[o.student_id]["year"][o.professional_year] = out[o.student_id]["year"].get(o.professional_year, 0) + o.additional_repeats
            else:
                out[o.student_id]["lifecycle"] += o.additional_repeats
    return out


async def repeat_status(db: AsyncSession, student_ids: list) -> dict:
    """student_id -> {"usage", "allowance", "blocked": {year: reason}} (blocked computed whether or not enforcement is switched on, for reporting)."""
    states, allow = await year_states(db, student_ids), await override_allowance(db, student_ids)
    out = {}
    for sid in student_ids:
        usage = ug_rules.repeat_usage(states[sid])
        blocked = {}
        for y in ug_rules_years():
            why = ug_rules.repeat_blocked(usage, y, settings.UG_YEAR_REPEAT_LIMIT, settings.UG_LIFECYCLE_REPEAT_LIMIT, allow[sid]["year"].get(y, 0), allow[sid]["lifecycle"])
            if why:
                blocked[y] = why
        out[sid] = {"usage": usage, "allowance": allow[sid], "blocked": blocked, "states": states[sid]}
    return out


async def repeat_blocked_many(db: AsyncSession, student_ids: list, year: int) -> dict:
    """student_id -> reason, for the students who may NOT be placed to repeat professional year `year` (only when the limits are enforced)."""
    if not settings.UG_REPEAT_LIMITS_ENFORCED or not student_ids:
        return {}
    st = await repeat_status(db, list(student_ids))
    return {sid: v["blocked"][year] for sid, v in st.items() if year in v["blocked"]}


# ── UG completion (internship eligibility) ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def academic_complete(db: AsyncSession, student_id: UUID) -> tuple:
    """(complete, reasons): every professional year 1-4 passed with NOTHING owed - no P, F / supplementary, AB / make-up, ordinary non-credit US and no outstanding NCC -
    and the 4th Professional result published as passed. Internship eligibility is exactly this gate."""
    reasons = []
    states = (await year_states(db, [student_id]))[student_id]
    for y, st in states.items():
        if st["outcome"] != "pass":
            reasons.append(f"{y}: {'not yet completed' if st['outcome'] == 'none' else st['outcome'].replace('_', ' ')}")
        ncc = ug_rules.ncc_outstanding(st)
        if ncc:
            reasons.append(f"{y}: NCC outstanding")
    published4 = (await db.execute(select(func.count()).select_from(UgYearResult).where(UgYearResult.student_id == student_id, UgYearResult.professional_year == 4,
                                                                                       UgYearResult.status == "published", UgYearResult.outcome == "pass"))).scalar_one()
    if not published4:
        reasons.append("4: no published passing result")
    return (not reasons, reasons)


def repeat_plan(held: dict, requested: Optional[list]) -> tuple:
    """Component-level supplementary / make-up (confirmed by AVFU): the student repeats ONLY the component(s) failed or missed; every other approved mark is retained.
    `held` = the attempt that currently controls the course (its entry's marks are already the combined, latest marks). `requested` = the component codes the teacher chose.
    -> (repeat_codes, retained {code: (mark, entry id where it was earned)}, error text or None). A component with no mark on the held attempt was MISSED and is always repeated;
    a make-up with nothing chosen repeats exactly the missed components."""
    entry, sheet = held["entry"], held["sheet"]
    by_id = {c.id: c.code for c in sheet.components}
    have = {by_id[m.component_id]: m for m in entry.marks if m.component_id in by_id and m.marks is not None}
    missed = {c for c in ug_calc.UG_CODES if c not in have}
    chosen = set(requested or [])
    if any(c not in ug_calc.UG_CODES for c in chosen):
        return set(), {}, "Unknown assessment component. Choose from: " + ", ".join(ug_calc.UG_CODES) + "."
    repeat = chosen or (missed if held["sheet_type"] != "revised" else set())
    if not repeat:
        return set(), {}, "Choose the assessment component(s) the student failed or missed - only those are repeated."
    if not missed <= repeat:
        return set(), {}, "The student missed " + ", ".join(ug_calc.NAMES[c] for c in sorted(missed - repeat)) + ": a missed component must be repeated."
    return repeat, {c: (have[c].marks, have[c].carried_from_entry_id or entry.id) for c in ug_calc.UG_CODES if c not in repeat}, None


def carried_codes(sheet, entry) -> set:
    """The components of this entry whose marks are retained copies of an earlier approved attempt (read-only here)."""
    by_id = {c.id: c.code for c in sheet.components}
    return {by_id[m.component_id] for m in entry.marks if m.carried_from_entry_id is not None and m.component_id in by_id}


async def student_state(db: AsyncSession, student_id: UUID, year: int) -> dict:
    return ug_rules.evaluate_year(year, (await load_attempts(db, [student_id], year)).get(student_id, []))


# ── UG gradesheet entry calculation (marks live in GradeEntryMark; the calculation is app.core.ug_calc) ──────────────────────────────────────────────────────────────

def entry_marks(sheet, entry) -> dict:
    by_id = {c.id: c.code for c in sheet.components}
    marks = {code: None for code in by_id.values()}
    for m in entry.marks:
        if m.component_id in by_id:
            marks[by_id[m.component_id]] = m.marks
    return marks


def component_maxima(sheet) -> dict:
    """code -> the gradesheet's own raw maximum of every UG component (internal tests, practicals, theory papers)."""
    return {c.code: c.max_marks for c in sheet.components if c.code in ug_calc.UG_CODES}


def absent_kind(entry) -> Optional[str]:
    """'authorized' (AB) / 'unauthorized' (F) / None. Same marker as PG/PhD (`grade_letter == 'AB'` on an authorised absence); the API never shows it as a grade."""
    if not entry.is_absent:
        return None
    return "authorized" if entry.grade_letter == "AB" else "unauthorized"


def is_su_sheet(sheet) -> bool:
    """A UG NON-CREDIT gradesheet: graded S / US by the teacher, no components and no marks (a UG marks sheet always has its seven components)."""
    return sheet.scheme == "ug" and not sheet.components


_NO_FIGURES = dict(internal_20=None, practical_40=None, theory_papers_40=None, theory_60=None, total_100=None, percent=None, grade_point=None, practical_pass=None,
                   theory_pass=None, course_pass=None, internal_complete=False, practical_complete=False, theory_papers_complete=False,
                   grace_theory_applied=None, grace_practical_applied=None)


def su_status(entry) -> str:
    """Outcome of a non-credit entry: attendance 60% or below -> P; absent -> AB (authorised) / F (unauthorised); otherwise the teacher's S / US. Attendance is required unless absent."""
    if entry.attendance_percent is None and not entry.is_absent:
        return "pending"
    picked = entry.grade_letter if entry.grade_letter in ug_calc.SU_STATUSES else None
    st = ug_calc.entry_status(entry.attendance_percent, entry.is_absent, absent_kind(entry), None if picked is None else picked == "S")
    return "US" if st == "F" and picked == "US" and not entry.is_absent else ("S" if st == "pass" else st)


def compute_entry(sheet, entry, grace: Optional[dict] = None) -> dict:
    """The converted figures (when the marks exist) plus `status` / `grade_point` / `percent` of the entry as it stands (`pending` until it can be decided). `grace`
    ({"theory": marks, "practical": marks}) is the approved moderation grace - only `graced_outcome` passes it."""
    if is_su_sheet(sheet):
        return {**_NO_FIGURES, "status": su_status(entry)}
    out = ug_calc.compute_course(entry_marks(sheet, entry), component_maxima(sheet), sheet.practical_pass_marks,
                                 (grace or {}).get("theory"), (grace or {}).get("practical"), sheet.theory_pass_marks)
    out["status"] = ug_calc.entry_status(entry.attendance_percent, entry.is_absent, absent_kind(entry), out["course_pass"])
    if out["status"] in ("P", "AB") or entry.is_absent:       # a student below the attendance bar, or absent, has no marks to convert (whatever was typed is ignored)
        out.update(internal_20=None, practical_40=None, theory_papers_40=None, theory_60=None, total_100=None, percent=None, grade_point=None, practical_pass=None, theory_pass=None, course_pass=None)
    return out


def teacher_complete(sheet, entry) -> bool:
    """What the TEACHER must enter: the attendance, and - unless the student is below the attendance bar (P) or absent - the 3 internal tests and 2 practicals."""
    if is_su_sheet(sheet):
        return su_status(entry) != "pending" and not ug_calc.p_absence_conflict(entry.attendance_percent, entry.is_absent)
    if entry.attendance_percent is None or ug_calc.p_absence_conflict(entry.attendance_percent, entry.is_absent):      # P-and-absent: pending AVFU, never complete
        return False
    out = compute_entry(sheet, entry)
    return out["status"] in ("P", "AB") or bool(entry.is_absent) or (out["internal_complete"] and out["practical_complete"])


def needs_theory(sheet, entry) -> bool:
    """The CoE enters the theory papers only for a student who sat the course (not P, not absent) of a marks-based course."""
    if is_su_sheet(sheet):
        return False
    return compute_entry(sheet, entry)["status"] not in ("P", "AB") and not entry.is_absent


def outcome_values(out: dict) -> dict:
    """The stored columns of a decided entry. A P / absent entry has no marks and no grade point; an F has grade point 0 (never a positive one)."""
    st = out["status"]
    if out["total_100"] is None:
        return dict(status=st, internal_20=None, practical_40=None, theory_papers_40=None, theory_60=None, total_100=None, percent=None,
                    grade_point=Decimal(0) if st == "F" else None, practical_pass=None, theory_pass=None, course_pass=None)
    return dict(status=st, internal_20=out["internal_20"], practical_40=out["practical_40"], theory_papers_40=out["theory_papers_40"], theory_60=out["theory_60"], total_100=out["total_100"],
                percent=out["percent"], grade_point=out["grade_point"] if st == "pass" else Decimal(0),
                practical_pass=out["practical_pass"], theory_pass=out["theory_pass"], course_pass=out["course_pass"])


async def upsert_outcome(db: AsyncSession, sheet, entry, entered_by: Optional[UUID]) -> Optional[UgEntryOutcome]:
    """Store the course outcome of one entry once it can be decided (P / absent: at once; otherwise when all seven marks exist); None (and any stale outcome removed) otherwise."""
    out = compute_entry(sheet, entry)
    existing = await db.get(UgEntryOutcome, entry.id)
    if out["status"] == "pending":
        if existing:
            await db.delete(existing)
        return None
    vals = dict(outcome_values(out), entered_by=entered_by, computed_at=datetime.now(timezone.utc))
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
