"""UG expansion - pure rules (no database): moderation grace in app.core.ug_calc, non-credit S / US and the NCC exception, and whole-year repeat counting / limits in
app.core.ug_rules. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_ug_expansion_rules"""
import sys
from decimal import Decimal as D

from app.core import ug_calc as C
from app.core import ug_rules as R

_n = [0]


def a(cal, course, status, sheet="new", ncc=False):
    _n[0] += 1
    return {"cal": cal, "calendar_id": f"cal{cal}", "finalized": _n[0], "course_id": course, "status": status, "sheet_type": sheet, "ncc": ncc}


def kinds(state):
    return sorted((o["kind"], o["course_id"]) for o in state["obligations"])


# marks: internal best two (30, 30) -> 20; papers (th1, th2) out of 100 -> /40; practicals 20 + 20 of 20 -> 40
def marks(th, pr=(20, 20), it=(30, 30, 0)):
    return {"it1": it[0], "it2": it[1], "it3": it[2], "pr1": pr[0], "pr2": pr[1], "th1": th[0], "th2": th[1]}


# ── grace ──────────────────────────────────────────────────────────────────────

def t_grace_is_added_before_the_pass_decision_and_can_turn_f_into_pass():
    # theory = 20 + (23.75 + 23.75) / 100 x 20 x ... -> papers (23.75, 23.75): 4.75 + 4.75 = 9.5 -> theory 29.5 / 60: F
    m = marks((D("23.75"), D("23.75")))
    base = C.compute_course(m)
    assert base["theory_60"] == D("29.500000") and base["theory_pass"] is False and base["course_pass"] is False
    g = C.compute_course(m, grace_theory=D("1"))
    assert g["theory_60"] == D("30.500000") and g["theory_pass"] is True and g["course_pass"] is True and g["grace_theory_applied"] == D("1.000000")
    assert g["total_100"] == base["total_100"] + 1 and g["practical_40"] == base["practical_40"] and g["grace_practical_applied"] is None   # never both components
    small = C.compute_course(marks((D("20"), D("20"))), grace_theory=D("1"))         # 28 + 1 = 29: still F
    assert small["theory_60"] == D("29.000000") and small["theory_pass"] is False


def t_grace_is_capped_at_the_component_maximum_and_never_redistributed():
    full = C.compute_course(marks((100, 90)))                                          # theory 20 + 38 = 58 / 60
    assert full["theory_60"] == D("58.000000")
    g = C.compute_course(marks((100, 90)), grace_theory=D("3"))
    assert g["theory_60"] == D("60.000000") and g["grace_theory_applied"] == D("2.000000")       # 58 + 3 -> 60, applied 2; the unused 1 is lost
    assert g["practical_40"] == full["practical_40"]                                                # not redistributed to practical
    at_max = C.compute_course(marks((100, 100)), grace_theory=D("3"))
    assert at_max["theory_60"] == D("60.000000") and at_max["grace_theory_applied"] == D("0.000000")
    p = C.compute_course(marks((50, 50), pr=(9, 9)), grace_practical=D("2.25"))                     # practical 18 + 2.25 = 20.25 >= 20: pass
    assert p["practical_40"] == D("20.250000") and p["practical_pass"] is True and p["grace_practical_applied"] == D("2.250000")


def t_grace_is_exact_and_idempotent():
    m = marks((D("33.33"), D("33.34")))
    first = C.compute_course(m, grace_theory=D("1.33"))
    again = C.compute_course(m, grace_theory=D("1.33"))
    assert first == again                                                              # pure: same inputs, same result
    assert C.compute_course(m) == C.compute_course(m, grace_theory=None)               # no grace -> identical to the original calculation


# ── non-credit and NCC ─────────────────────────────────────────────────────────

def t_s_clears_and_an_ordinary_non_credit_us_is_an_f():
    st = R.evaluate_year(2, [a(1, "c1", "pass"), a(1, "nc", "S")])
    assert st["outcome"] == "pass" and st["progression_allowed"]
    st = R.evaluate_year(2, [a(1, "c1", "pass"), a(1, "nc", "US")])
    assert st["outcome"] == "withheld" and st["f_count"] == 1 and kinds(st) == [("supplementary", "nc")] and not st["progression_allowed"]
    assert R.may_take(st, "nc") == "revised"
    st = R.evaluate_year(2, [a(1, "c1", "F"), a(1, "c2", "F"), a(1, "nc", "US")])          # US counts toward the F limit (2 in later years)
    assert st["outcome"] == "repeat_year" and st["f_count"] == 3
    st = R.evaluate_year(2, [a(1, "c1", "pass"), a(1, "nc", "US"), a(1, "nc", "US", "revised")])   # failed supplementary -> whole-year repeat
    assert st["outcome"] == "repeat_year"


def t_ncc_us_never_blocks_progression_never_counts_as_f_and_stays_outstanding():
    st = R.evaluate_year(1, [a(1, "c1", "pass"), a(1, "ncc", "US", ncc=True)])
    assert st["outcome"] == "pass" and st["progression_allowed"] and st["f_count"] == 0
    assert kinds(st) == [("ncc_outstanding", "ncc")] and R.ncc_outstanding(st) == ["ncc"] and R.may_take(st, "ncc") == "revised"
    st = R.evaluate_year(2, [a(1, "c1", "F"), a(1, "c2", "F"), a(1, "ncc", "US", ncc=True)])  # 2 F = within the limit: NCC does not push it over
    assert st["outcome"] == "withheld" and st["f_count"] == 2
    assert R.repeat_usage({1: R.evaluate_year(1, [a(1, "ncc", "US", ncc=True)])})["total"] == 0      # never a whole-year repeat event
    cleared = R.evaluate_year(1, [a(1, "c1", "pass"), a(1, "ncc", "US", ncc=True), a(3, "ncc", "S", "revised", ncc=True)])   # cleared later (e.g. in the 4th year)
    assert cleared["outcome"] == "pass" and R.ncc_outstanding(cleared) == []


# ── whole-year repeat counting ─────────────────────────────────────────────────

def _fail_year(cal, year=2):
    return [a(cal, "c1", "F"), a(cal, "c2", "F"), a(cal, "c3", "F")]           # 3 F > limit 2 -> repeat_year


def t_one_whole_year_failure_counts_once_whatever_the_number_of_sheets():
    att = _fail_year(1) + [a(1, "c1", "F", "make_up")]                      # an extra sheet in the same academic year: still one verdict
    u = R.repeat_usage({2: R.evaluate_year(2, att)})
    assert u["per_year"][2] == 1 and u["total"] == 1 and u["latest_is_repeat"][2]


def t_failed_supplementary_counts_successful_does_not_and_p_only_never_counts():
    failed = [a(1, "c1", "F"), a(1, "c2", "pass"), a(1, "c1", "F", "revised")]
    assert R.repeat_usage({2: R.evaluate_year(2, failed)})["total"] == 1
    ok = [a(1, "c1", "F"), a(1, "c2", "pass"), a(1, "c1", "pass", "revised")]
    assert R.repeat_usage({2: R.evaluate_year(2, ok)})["total"] == 0
    p_only = [a(1, "c1", "P"), a(1, "c2", "pass"), a(2, "c1", "pass")]
    assert R.repeat_usage({2: R.evaluate_year(2, p_only)})["total"] == 0
    withheld = [a(1, "c1", "F"), a(1, "c2", "pass")]                         # supplementary pending: not an event
    assert R.repeat_usage({2: R.evaluate_year(2, withheld)})["total"] == 0


def t_a_reversed_verdict_stops_counting():
    reversed_ = [a(1, "c1", "F"), a(1, "c2", "F"), a(1, "c3", "F"), a(1, "c3", "pass", "make_up")]   # the controlling attempt of c3 is now a pass: 2 F, within the limit
    assert R.repeat_usage({2: R.evaluate_year(2, reversed_)})["total"] == 0


def t_each_academic_year_of_failure_is_one_event_and_the_limits_hold():
    two = _fail_year(1) + _fail_year(2)
    three = two + _fail_year(3)
    u2, u3 = R.repeat_usage({2: R.evaluate_year(2, two)}), R.repeat_usage({2: R.evaluate_year(2, three)})
    assert u2["per_year"][2] == 2 and u3["per_year"][2] == 3
    assert R.repeat_blocked(u2, 2, 2, 4) is None                              # second repeat allowed
    assert "professional year" in R.repeat_blocked(u3, 2, 2, 4)              # the third whole-year failure of the same year is blocked
    assert R.repeat_blocked(u3, 2, 2, 4, year_extra=1) is None                # Super Admin override: +1 for that year; the count stays 3
    assert u3["per_year"][2] == 3
    life = {1: R.evaluate_year(1, [a(1, "c1", "F"), a(1, "c2", "F"), a(1, "c3", "F"), a(1, "c4", "F")] + [a(2, x, "F") for x in ("c1", "c2", "c3", "c4")]),
            2: R.evaluate_year(2, _fail_year(3) + _fail_year(4) + _fail_year(5))}
    u = R.repeat_usage(life)
    assert u["total"] == 5 and "lifecycle" in R.repeat_blocked(u, 2, None, 4)
    assert R.repeat_blocked(u, 2, None, 4, lifecycle_extra=1) is None
    passed = R.repeat_usage({2: R.evaluate_year(2, _fail_year(1) + [a(2, c, "pass") for c in ("c1", "c2", "c3")])})
    assert passed["per_year"][2] == 1 and R.repeat_blocked(passed, 2, 0, 0) is None          # only a PENDING whole-year repeat is ever blocked


TESTS = [
    ("grace before the pass decision; can turn F into pass", t_grace_is_added_before_the_pass_decision_and_can_turn_f_into_pass),
    ("grace capped at the component maximum (58 + 3 -> 60, applied 2), never redistributed", t_grace_is_capped_at_the_component_maximum_and_never_redistributed),
    ("grace is exact and idempotent", t_grace_is_exact_and_idempotent),
    ("non-credit: S clears; ordinary US = F (limit, supplementary, failed supplementary)", t_s_clears_and_an_ordinary_non_credit_us_is_an_f),
    ("NCC US: no progression block, not an F, not a repeat event, stays outstanding until S", t_ncc_us_never_blocks_progression_never_counts_as_f_and_stays_outstanding),
    ("one whole-year failure = one event regardless of sheets", t_one_whole_year_failure_counts_once_whatever_the_number_of_sheets),
    ("failed supplementary counts; successful / P-only / pending do not", t_failed_supplementary_counts_successful_does_not_and_p_only_never_counts),
    ("a reversed verdict stops counting", t_a_reversed_verdict_stops_counting),
    ("per-year limit 2, lifecycle 4, additive overrides, counts preserved", t_each_academic_year_of_failure_is_one_event_and_the_limits_hold),
]

if __name__ == "__main__":
    bad = 0
    for name, fn in TESTS:
        try:
            fn()
            print("PASS", name)
        except Exception as exc:  # noqa: BLE001
            bad += 1
            import traceback
            print("FAIL", name, "->", type(exc).__name__, exc, traceback.format_exc().splitlines()[-3])
    print(f"\n{len(TESTS) - bad} passed, {bad} failed")
    sys.exit(1 if bad else 0)
