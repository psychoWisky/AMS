"""UG academic rules - the P / F / AB outcomes of a professional year, what the student still owes, and whether the student may progress. Pure functions: no database,
no PG/PhD code. Every AVFU-confirmed rule lives here (and in app.core.ug_calc); policy points AVFU has NOT decided are single, named functions marked `POLICY`.

Confirmed rules
* P  = attendance 60% or below: a SEPARATE obligation (never F, never counted in the F limit). Only that course is repeated, with the next eligible batch; the student does
       not progress while it is uncleared. Repeating it does not require repeating the other courses of the year.
* F  = unauthorised absence, or failed on the marks / pass requirements. Limit per professional year: 1st = 3 F courses, 2nd / 3rd / 4th = 2.
       More F courses than the limit -> the WHOLE professional year is repeated (all courses). Within the limit -> a supplementary examination (a REVISED gradesheet) for each
       F course; if even one is failed -> the whole professional year is repeated.
* AB = authorised absence: not an F, a Make-up gradesheet later; a failed Make-up becomes F and then follows the F rules.
* P and F are independent: a student with P in one course and F in several within the limit owes the supplementary examinations AND the P-course repeat; failing any
  supplementary also means repeating the whole year.
The latest approved result of a course (revised / make-up included) controls the current outcome; every earlier attempt is kept.
* Non-credit courses (S / US, no marks, never in the GPA): S = cleared; an ORDINARY non-credit US is treated exactly as an F (F limit, supplementary, failed
  supplementary -> whole-year repeat, blocks progression).
* NCC (professional years 1-3) is the exception: an NCC US is an `ncc_outstanding` obligation - NOT counted as an F, never `withheld` / `repeat_year`, never blocks
  progression, never a whole-year repeat event; it stays visible until an S clears it (any later year, including the 4th) and must be cleared before the student has
  completed every UG academic requirement (internship eligibility, `academic_complete`).
* Whole-year repeat limits: a repeat EVENT = one academic year of a professional year whose settled verdict is `repeat_year` (`repeat_usage`).
"""
from decimal import Decimal
from typing import Optional

from app.core.grading_calc import compute_cgpa, compute_gpa, format_gpa

F_LIMIT_FIRST_YEAR, F_LIMIT_LATER_YEARS = 3, 2
OUTCOMES = ("pass", "withheld", "repeat_year")           # of a professional-year result; "none" = nothing finalised yet
OBLIGATION_LABELS = {"supplementary": "Supplementary examination (Revised gradesheet)", "make_up": "Make-up examination (Make-up gradesheet)",
                     "repeat_course": "Repeat the course with the next eligible batch (attendance)", "repeat_year": "Repeat the whole professional year",
                     "ncc_outstanding": "NCC outstanding (Unsatisfactory) - to be cleared before internship"}


def f_limit(year: int) -> int:
    return F_LIMIT_FIRST_YEAR if year == 1 else F_LIMIT_LATER_YEARS


def effective_status(a: dict) -> str:
    """The status the year rules use: S -> pass; an ordinary non-credit US -> F; an NCC US -> 'NCC' (deferred, outside the F rules); otherwise the stored status."""
    st = a["status"]
    if st == "S":
        return "pass"
    if st == "US":
        return "NCC" if a.get("ncc") else "F"
    return st


def _judge(chain: dict, year: int) -> dict:
    eff = {c: effective_status(a) for c, a in chain.items()}
    f_courses = [c for c, a in chain.items() if eff[c] == "F"]
    failed_supplementary = [c for c in f_courses if chain[c]["sheet_type"] == "revised"]
    repeat_year = len(f_courses) > f_limit(year) or bool(failed_supplementary)
    obligations = []
    if repeat_year:
        reason = ("a supplementary examination was failed" if failed_supplementary else f"{len(f_courses)} F courses exceed the limit of {f_limit(year)}")
        obligations.append({"kind": "repeat_year", "course_id": None, "reason": reason})
    for c, a in chain.items():
        if eff[c] == "P":
            obligations.append({"kind": "repeat_course", "course_id": c, "reason": "attendance 60% or below"})
        elif not repeat_year and eff[c] == "F":
            obligations.append({"kind": "supplementary", "course_id": c, "reason": "US (non-credit)" if a["status"] == "US" else "F"})
        elif eff[c] == "AB":
            obligations.append({"kind": "make_up", "course_id": c, "reason": "authorised absence"})
    outcome = "repeat_year" if repeat_year else ("withheld" if obligations else "pass")
    if not repeat_year:     # NCC: listed, but never part of the outcome / progression decision
        obligations += [{"kind": "ncc_outstanding", "course_id": c, "reason": "NCC Unsatisfactory (US)"} for c in chain if eff[c] == "NCC"]
    return {"outcome": outcome, "f_count": len(f_courses), "f_limit": f_limit(year), "obligations": obligations, "repeat_year": repeat_year}


def evaluate_year(year: int, attempts: list) -> dict:
    """`attempts`: every FINALISED course attempt of ONE student in professional year `year`, each {"cal": sortable calendar key, "finalized": sortable, "course_id", "status"
    (pass/F/P/AB), "sheet_type" (new/revised/make_up), ...}. -> {"outcome", "chain" (course_id -> the attempt that currently controls it), "f_count", "f_limit", "obligations",
    "progression_allowed"}. A professional-year attempt = one academic year; after a whole-year repeat the next academic year starts a fresh chain, otherwise the courses
    of a later academic year (the P repeats) replace the earlier attempt of the same course."""
    if not attempts:
        return {"outcome": "none", "chain": {}, "f_count": 0, "f_limit": f_limit(year), "obligations": [], "progression_allowed": True, "verdicts": []}
    chain, fresh, verdict, required, verdicts = {}, True, None, set(), []
    for cal in sorted({a["cal"] for a in attempts}):
        latest = {}
        for a in sorted((a for a in attempts if a["cal"] == cal), key=lambda a: a["finalized"]):
            latest[a["course_id"]] = a
        chain = dict(latest) if fresh else {**chain, **latest}
        verdict = _judge(chain, year)
        if required and not verdict["repeat_year"]:
            # A whole-year repeat means EVERY course of the year is done again: a repeated course that passed must not make the year look cleared while the others are still to be repeated.
            for c in sorted(required - set(chain), key=str):
                verdict["obligations"].append({"kind": "repeat_course", "course_id": c, "reason": "repeated professional year: course not yet repeated"})
            if verdict["obligations"]:
                verdict["outcome"] = "withheld"
        if verdict["repeat_year"]:
            required = required | set(chain)
        elif not required - set(chain):
            required = set()
        fresh = verdict["repeat_year"]
        verdicts.append({"cal": cal, "calendar_id": next(a.get("calendar_id") for a in attempts if a["cal"] == cal), "outcome": verdict["outcome"]})
    return {**verdict, "chain": chain, "progression_allowed": verdict["outcome"] == "pass", "verdicts": verdicts}


def may_take(state: dict, course_id) -> Optional[str]:
    """Which UG gradesheet type (if any) a student's course may still be put on: 'revised' (supplementary for F), 'make_up' (AB), else None."""
    for o in state["obligations"]:
        if o["course_id"] == course_id:
            return {"supplementary": "revised", "make_up": "make_up", "ncc_outstanding": "revised"}.get(o["kind"])
    return None


def enrolment_scope(state: dict):
    """Who a student joins when the next batch reaches this professional year: the string 'all' (first attempt, or a whole-year repeat: every course) or the SET of course ids of
    the P repeats (empty = the student owes nothing to the next batch)."""
    if state["outcome"] in ("none", "repeat_year"):
        return "all"
    return {o["course_id"] for o in state["obligations"] if o["kind"] == "repeat_course"}


# POLICY (AVFU has not decided): a professional-year GPA is calculated only when EVERY course of the year has a passing result - while a course is P, F or AB
# the year is withheld and has no GPA (the PG/PhD rule for an outstanding AB / F is the same: "WH"). Change this one function if AVFU decides otherwise.
def gpa_applicable(outcome: str) -> bool:
    return outcome == "pass"


def year_gpa(lines: list) -> Optional[Decimal]:
    """GPA = sum(course grade point x credits) / sum(credits), full precision (6 dp truncated) - the PG/PhD formula over a professional year. `lines`: {"credits", "grade_point"}."""
    credits = sum((Decimal(str(l["credits"])) for l in lines), Decimal(0))
    points = sum((Decimal(str(l["grade_point"])) * Decimal(str(l["credits"])) for l in lines), Decimal(0))
    return compute_gpa(points, credits)


def cgpa(year_gpas: list) -> Optional[Decimal]:
    """CGPA = simple (not credit-weighted) average of the published professional-year GPAs; none until the second professional year (as PG/PhD's first semester)."""
    return compute_cgpa(year_gpas)


show3 = format_gpa      # 3-decimal truncated display of a GPA / CGPA


def ncc_outstanding(state: dict) -> list:
    """The NCC courses of this professional year still Unsatisfactory (course ids)."""
    return [o["course_id"] for o in state["obligations"] if o["kind"] == "ncc_outstanding"]


def repeat_usage(states: dict) -> dict:
    """Whole-year repeat events from the per-year states (`states`: professional year -> `evaluate_year` result, built ONLY from approved gradesheet outcomes).
    One event = one academic year (calendar) of a professional year whose SETTLED verdict is `repeat_year`: every New / Revised / Make-up sheet of that academic year
    is folded into the one verdict, so recompiling, result versions or extra sheets can never add an event; a verdict later reversed simply stops counting.
    P-only repeats, supplementary / Make-up examinations and NCC are never events by themselves. -> {"per_year": {year: n}, "total": n, "events": [...],
    "latest_is_repeat": {year: bool}}."""
    per_year, events, latest = {}, [], {}
    for year, st in sorted(states.items()):
        ev = [v for v in st.get("verdicts", []) if v["outcome"] == "repeat_year"]
        per_year[year] = len(ev)
        events += [{"professional_year": year, "calendar_id": v["calendar_id"]} for v in ev]
        latest[year] = bool(st.get("verdicts")) and st["verdicts"][-1]["outcome"] == "repeat_year"
    return {"per_year": per_year, "total": len(events), "events": events, "latest_is_repeat": latest}


def repeat_blocked(usage: dict, year: int, year_limit, lifecycle_limit, year_extra: int = 0, lifecycle_extra: int = 0):
    """Why a student may NOT be placed to repeat professional year `year` (None = allowed). Only a pending whole-year repeat of that year is ever blocked; the limits are
    the confirmed 2 per professional year and 4 over the lifecycle, plus any Super Admin override (additive; counts are never reset)."""
    if not usage["latest_is_repeat"].get(year):
        return None
    if year_limit is not None and usage["per_year"].get(year, 0) > year_limit + year_extra:
        return f"the whole-year repeat limit of this professional year is reached ({usage['per_year'][year]} whole-year failures; allowed repeats: {year_limit + year_extra})"
    if lifecycle_limit is not None and usage["total"] > lifecycle_limit + lifecycle_extra:
        return f"the UG lifecycle whole-year repeat limit is reached ({usage['total']} whole-year repeat events; allowed: {lifecycle_limit + lifecycle_extra})"
    return None
