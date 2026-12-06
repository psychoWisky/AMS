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
Rounding is isolated here: stored figures are rounded to 6 decimal places and shown to 2 (`display2`) - AVFU has not confirmed any rounding policy.
There is NO letter grade, grade point, GPA or F rule for UG.
"""
from decimal import ROUND_HALF_UP, Decimal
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


def component_specs(practical_max: Decimal = DEFAULT_PRACTICAL_RAW_MAX) -> list[dict]:
    """The fixed gradesheet components of a UG course (same shape as the PG `GradesheetComponent` specs)."""
    pm = Decimal(practical_max)
    if pm <= 0:
        raise ValueError("The practical maximum must be greater than zero.")
    raw = {"it1": INTERNAL_RAW_MAX, "it2": INTERNAL_RAW_MAX, "it3": INTERNAL_RAW_MAX, "pr1": pm, "pr2": pm, "th1": THEORY_RAW_MAX, "th2": THEORY_RAW_MAX}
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


def compute_course(marks: Mapping[str, object], practical_max: Optional[Mapping[str, object]] = None) -> dict:
    """`marks`: code -> raw mark (None / missing = not entered). `practical_max`: code -> raw maximum of pr1 / pr2 (default 20).
    Returns the converted figures as Decimals plus the completeness / pass flags. A part that can not be computed yet is None; `course_pass` is None until every
    one of the seven marks is present."""
    pmax = {c: _frac((practical_max or {}).get(c)) or Fraction(DEFAULT_PRACTICAL_RAW_MAX) for c in PRACTICAL_CODES}
    it = [_frac(marks.get(c)) for c in INTERNAL_CODES]
    pr = [_frac(marks.get(c)) for c in PRACTICAL_CODES]
    th = [_frac(marks.get(c)) for c in THEORY_CODES]
    internal_ok, practical_ok, theory_ok = all(x is not None for x in it), all(x is not None for x in pr), all(x is not None for x in th)

    internal = practical = papers = None
    if internal_ok:
        converted = sorted((x * INTERNAL_EACH / Fraction(INTERNAL_RAW_MAX) for x in it), reverse=True)          # best two of the three converted scores
        internal = sum(converted[:INTERNAL_COUNTED], Fraction(0))
    if practical_ok:
        practical = sum((x * PRACTICAL_EACH / pmax[c] for x, c in zip(pr, PRACTICAL_CODES)), Fraction(0))
    if theory_ok:
        papers = sum((x * THEORY_PAPER_EACH / Fraction(THEORY_RAW_MAX) for x in th), Fraction(0))

    theory = internal + papers if internal is not None and papers is not None else None
    total = theory + practical if theory is not None and practical is not None else None
    theory_pass = None if theory is None else theory >= THEORY_PASS
    practical_pass = None if practical is None else practical >= PRACTICAL_PASS
    course_pass = None if total is None else bool(theory_pass and practical_pass)
    d = lambda x: None if x is None else q6(x)   # noqa: E731
    return {
        "internal_20": d(internal), "practical_40": d(practical), "theory_papers_40": d(papers), "theory_60": d(theory), "total_100": d(total),
        "internal_complete": internal_ok, "practical_complete": practical_ok, "theory_papers_complete": theory_ok,
        "practical_pass": practical_pass, "theory_pass": theory_pass, "course_pass": course_pass,
    }


def in_range(value, maximum) -> bool:
    return value is not None and 0 <= Decimal(str(value)) <= Decimal(str(maximum))
