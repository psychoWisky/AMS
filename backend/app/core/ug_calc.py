"""UG (professional-year) course calculation. Pure functions - no database, no PG/PhD grading code.

Confirmed AVFU structure of ONE UG course (total 100):
    Internal assessment: three tests, each out of 30; each is converted to a score out of 10 (x 10/30); the BEST TWO converted scores count      -> 20
    Practical:           two practical examinations, each converted to a score out of 20 (x 20 / raw maximum)                                    -> 40
    External theory:     two papers, each out of 100, each converted to a score out of 20 (x 20/100); entered by the CoE                         -> 40
    THEORY total  = best-two internal (20) + theory papers (40)     = 60      pass: at least 30 / 60
    PRACTICAL total = practical 1 + practical 2                      = 40      pass: at least 20 / 40
    COURSE total  = theory (60) + practical (40)                    = 100
The two pass conditions are INDEPENDENT and both are mandatory: a high aggregate never compensates a missed threshold.

Arithmetic is exact: every conversion is a rational number (`Fraction`), so a pass decision is never taken on a rounded value (e.g. 29.999999999 never becomes 30).
Stored figures are rounded to 6 decimal places and shown to 3 (`display3`, e.g. 40/60 practical -> 13.333 / 20); a pass decision never uses a rounded value.

Numerical grading (confirmed by AVFU, same approach as PG/PhD): percentage = total / 100 x 100 rounded half-up to 2 dp; grade point = percentage / 10 truncated to 3 dp.
A course that is F (failed, or absent without authorisation) has grade point 0 - never a positive one. P (attendance), F and AB are outcome STATUSES, not letter grades:
UG never has an alphabetical grade (O, A+, A ...).
"""
import math
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from fractions import Fraction
from typing import Mapping, Optional

INTERNAL_CODES = ("it1", "it2", "it3")
PRACTICAL_CODES = ("pr1", "pr2")
THEORY_CODES = ("th1", "th2")                      # entered by the Controller of Examination only
UG_CODES = INTERNAL_CODES + PRACTICAL_CODES + THEORY_CODES
TEACHER_CODES = INTERNAL_CODES + PRACTICAL_CODES   # entered by the Course Teacher

NAMES = {"it1": "Internal Test 1", "it2": "Internal Test 2", "it3": "Internal Test 3", "pr1": "Practical 1", "pr2": "Practical 2",
         "th1": "Theory Paper 1", "th2": "Theory Paper 2"}
INTERNAL_RAW_MAX = Decimal("30")
THEORY_RAW_MAX = Decimal("100")
# AVFU has not supplied the raw maximum of the practical examinations: it is configurable per gradesheet. 20 is only the default (factor 1) used until AVFU says otherwise.
DEFAULT_PRACTICAL_RAW_MAX = Decimal("20")

INTERNAL_EACH, INTERNAL_COUNTED = Fraction(10), 2
PRACTICAL_EACH = Fraction(20)
THEORY_PAPER_EACH = Fraction(20)
THEORY_PASS, PRACTICAL_PASS = Fraction(30), Fraction(20)
THEORY_MAX, PRACTICAL_MAX, COURSE_MAX = 60, 40, 100

_6 = Decimal("0.000001")
_2 = Decimal("0.01")
_3 = Decimal("0.001")

ATTENDANCE_P_MAX = Decimal("60")         # attendance of 60% or BELOW = P (more than 60% is fine)
STATUSES = ("pass", "F", "P", "AB")
SU_STATUSES = ("S", "US")               # UG non-credit courses (no marks, no grade point)
# Prescribed converted maximum of ONE component (the CoE conversion facility never changes these; it only shows / previews the same conversion).
CONVERTED_MAX = {"it1": Decimal(10), "it2": Decimal(10), "it3": Decimal(10), "pr1": Decimal(20), "pr2": Decimal(20), "th1": Decimal(20), "th2": Decimal(20)}


def component_specs(practical_max: Decimal = DEFAULT_PRACTICAL_RAW_MAX, internal_max: Decimal = INTERNAL_RAW_MAX, theory_max: Decimal = THEORY_RAW_MAX) -> list[dict]:
    """The fixed gradesheet components of a UG course (same shape as the PG `GradesheetComponent` specs). The RAW maximum of each internal test, practical and theory
    paper is chosen by the course teacher per gradesheet (defaults 30 / 20 / 100); the CONVERTED maxima (10 / 20 / 20) never change."""
    pm, im, tm = Decimal(practical_max), Decimal(internal_max), Decimal(theory_max)
    for value, label in ((pm, "practical"), (im, "internal test"), (tm, "theory paper")):
        if value <= 0:
            raise ValueError(f"The {label} maximum must be greater than zero.")
    raw = {"it1": im, "it2": im, "it3": im, "pr1": pm, "pr2": pm, "th1": tm, "th2": tm}
    return [{"code": c, "name": NAMES[c], "component_type": "practical" if c in PRACTICAL_CODES else "theory", "max_marks": raw[c], "sort_order": n} for n, c in enumerate(UG_CODES)]


def _frac(v) -> Optional[Fraction]:
    if v is None or v == "":
        return None
    return Fraction(Decimal(str(v)))


def q6(x: Fraction) -> Decimal:
    """Exact rational -> stored Decimal (6 dp, half up)."""
    return (Decimal(x.numerator) / Decimal(x.denominator)).quantize(_6, rounding=ROUND_HALF_UP)


def display2(v) -> Optional[str]:
    """Two-decimal display of a stored figure (half up). Display only - never used for a pass decision."""
    return None if v is None else str(Decimal(str(v)).quantize(_2, rounding=ROUND_HALF_UP))


def display3(v) -> Optional[str]:
    """Three-decimal display of a converted figure (half up): 13.3333 -> 13.333. Display only - never used for a pass decision."""
    return None if v is None else str(Decimal(str(v)).quantize(_3, rounding=ROUND_HALF_UP))


def percent_of(total: Fraction) -> Decimal:
    """Percentage of a course total out of 100, rounded half-up to 2 dp from the EXACT value."""
    return (Decimal(math.floor(total * 100 + Fraction(1, 2))) / 100).quantize(_2)


def grade_point_of(percent: Decimal) -> Decimal:
    """Grade point = percentage / 10 truncated to 3 dp (86.67 -> 8.667)."""
    return (percent / Decimal(10)).quantize(_3, rounding=ROUND_DOWN)


def convert(raw, raw_max, code: str) -> Decimal:
    """CoE conversion: a raw mark out of `raw_max` -> the PRESCRIBED converted maximum of this component (it1-3: 10, pr1/pr2: 20, th1/th2: 20), 3 dp half-up. 40/60 practical -> 13.333."""
    r, m = _frac(raw), _frac(raw_max)
    if code not in CONVERTED_MAX:
        raise ValueError("Unknown UG component.")
    if r is None or m is None or m <= 0 or r < 0 or r > m:
        raise ValueError("The raw mark must be between 0 and the raw maximum, and the maximum must be above zero.")
    return _q3(r * Fraction(CONVERTED_MAX[code]) / m)


def _q3(x: Fraction) -> Decimal:
    return (Decimal(x.numerator) / Decimal(x.denominator)).quantize(_3, rounding=ROUND_HALF_UP)


# POLICY - PENDING AVFU CONFIRMATION. What happens when the attendance is 60% or below (P) AND the student was also absent from an examination (authorised = AB, unauthorised = F)
# is NOT decided. This is the ONE place it is decided: None = unresolved (the entry has no outcome, cannot be submitted and cannot be saved in that combination; ordinary P, AB and
# F entries are unaffected). When AVFU decides, set it to "P" (the attendance obligation wins) or "absence" (the absence outcome AB / F wins) - nothing else needs to change.
P_ABSENCE_PRECEDENCE: Optional[str] = None


def below_attendance_bar(attendance) -> bool:
    a = _frac(attendance)
    return a is not None and a <= Fraction(ATTENDANCE_P_MAX)


def p_absence_conflict(attendance, is_absent: bool) -> bool:
    """True while an entry is in the undecided overlap (attendance 60% or below AND absent) and no precedence has been confirmed."""
    return P_ABSENCE_PRECEDENCE is None and bool(is_absent) and below_attendance_bar(attendance)


def entry_status(attendance, is_absent: bool, absent_type: Optional[str], course_pass: Optional[bool]) -> str:
    """The outcome of one student in one course attempt: 'P' (attendance 60% or below - a separate obligation, never F), 'AB' (authorised absence), 'F' (unauthorised
    absence, or failed on the marks) or 'pass'; 'pending' while it can not be decided yet - including the P-and-absent overlap until AVFU confirms the precedence
    (`P_ABSENCE_PRECEDENCE`)."""
    low = below_attendance_bar(attendance)
    if low and is_absent:
        if P_ABSENCE_PRECEDENCE is None:
            return "pending"
        if P_ABSENCE_PRECEDENCE == "P":
            return "P"
    elif low:
        return "P"
    if is_absent:
        return "AB" if absent_type == "authorized" else "F"
    if course_pass is None:
        return "pending"
    return "pass" if course_pass else "F"


def compute_course(marks: Mapping[str, object], practical_max: Optional[Mapping[str, object]] = None, practical_pass=None, grace_theory=None, grace_practical=None,
                   theory_pass=None) -> dict:
    """`marks`: code -> raw mark (None / missing = not entered). `practical_max`: code -> raw maximum of ANY component (the gradesheet's own; missing codes default to
    internal 30, practical 20, theory paper 100). `theory_pass`: the gradesheet's Theory pass mark out of 60 (default 30). `practical_pass`: the raw pass mark of a practical
    examination chosen by the gradesheet's teacher (same scale as its maximum); the practical passes when the converted total reaches the same proportion of 40
    (default: half the maximum = 20 / 40).
    Returns the converted figures as Decimals plus the completeness / pass flags. A part that can not be computed yet is None; `course_pass` is None until every
    one of the seven marks is present.
    MODERATION GRACE (`grace_theory` / `grace_practical`, from an approved moderation proposal): added to the converted Theory (/60) or Practical (/40) total BEFORE the
    pass decision, capped at the component maximum (58 + 3 -> 60, applied 2; unused grace is never redistributed). The raw marks are never changed; the grace actually
    applied is returned as `grace_theory_applied` / `grace_practical_applied`. Exact arithmetic, so recomputing is idempotent."""
    defaults = {**{c: INTERNAL_RAW_MAX for c in INTERNAL_CODES}, **{c: DEFAULT_PRACTICAL_RAW_MAX for c in PRACTICAL_CODES}, **{c: THEORY_RAW_MAX for c in THEORY_CODES}}
    raw_max = {c: _frac((practical_max or {}).get(c)) or Fraction(defaults[c]) for c in UG_CODES}
    pmax = {c: raw_max[c] for c in PRACTICAL_CODES}
    it = [_frac(marks.get(c)) for c in INTERNAL_CODES]
    pr = [_frac(marks.get(c)) for c in PRACTICAL_CODES]
    th = [_frac(marks.get(c)) for c in THEORY_CODES]
    internal_ok, practical_ok, theory_ok = all(x is not None for x in it), all(x is not None for x in pr), all(x is not None for x in th)

    internal = practical = papers = None
    if internal_ok:
        converted = sorted((x * INTERNAL_EACH / raw_max[c] for x, c in zip(it, INTERNAL_CODES)), reverse=True)          # best two of the three converted scores
        internal = sum(converted[:INTERNAL_COUNTED], Fraction(0))
    if practical_ok:
        practical = sum((x * PRACTICAL_EACH / pmax[c] for x, c in zip(pr, PRACTICAL_CODES)), Fraction(0))
    if theory_ok:
        papers = sum((x * THEORY_PAPER_EACH / raw_max[c] for x, c in zip(th, THEORY_CODES)), Fraction(0))

    theory = internal + papers if internal is not None and papers is not None else None
    gt = gp = None
    if theory is not None and _frac(grace_theory):
        gt = max(Fraction(0), min(_frac(grace_theory), Fraction(THEORY_MAX) - theory))
        theory += gt
    if practical is not None and _frac(grace_practical):
        gp = max(Fraction(0), min(_frac(grace_practical), Fraction(PRACTICAL_MAX) - practical))
        practical += gp
    total = theory + practical if theory is not None and practical is not None else None
    p_threshold = PRACTICAL_PASS if practical_pass is None else Fraction(PRACTICAL_MAX) * _frac(practical_pass) / pmax["pr1"]
    t_threshold = _frac(theory_pass) if _frac(theory_pass) else THEORY_PASS      # an unset / zero stored value means the 30 / 60 default
    theory_pass = None if theory is None else theory >= t_threshold
    practical_pass = None if practical is None else practical >= p_threshold
    course_pass = None if total is None else bool(theory_pass and practical_pass)
    d = lambda x: None if x is None else q6(x)   # noqa: E731
    percent = None if total is None else percent_of(total)
    return {
        "percent": percent, "grade_point": None if percent is None else grade_point_of(percent),
        "internal_20": d(internal), "practical_40": d(practical), "theory_papers_40": d(papers), "theory_60": d(theory), "total_100": d(total),
        "internal_complete": internal_ok, "practical_complete": practical_ok, "theory_papers_complete": theory_ok,
        "practical_pass": practical_pass, "theory_pass": theory_pass, "course_pass": course_pass,
        "grace_theory_applied": d(gt), "grace_practical_applied": d(gp),
    }


def in_range(value, maximum) -> bool:
    return value is not None and 0 <= Decimal(str(value)) <= Decimal(str(maximum))
