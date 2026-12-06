"""UG professional-year course calculation (app/core/ug_calc.py): best-two internal, every conversion, the INDEPENDENT pass thresholds (theory 30/60, practical 20/40),
exact boundaries and the configurable practical maximum. Pure - no database. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_ug_calc"""
import sys
from decimal import Decimal as D

from app.core import ug_calc
from app.core.ug_calc import compute_course as calc, display2


def marks(it=(30, 30, 30), pr=(20, 20), th=(100, 100)):
    return {"it1": it[0], "it2": it[1], "it3": it[2], "pr1": pr[0], "pr2": pr[1], "th1": th[0], "th2": th[1]}


def t_full_marks_is_100_with_60_theory_and_40_practical():
    r = calc(marks())
    assert (r["internal_20"], r["practical_40"], r["theory_papers_40"], r["theory_60"], r["total_100"]) == (D(20), D(40), D(40), D(60), D(100)), r
    assert r["theory_pass"] and r["practical_pass"] and r["course_pass"]


def t_best_two_of_three_internal_tests_each_converted_out_of_10():
    assert calc(marks(it=(30, 15, 0)))["internal_20"] == D(15)           # 10 + 5 (the 0 is dropped)
    assert calc(marks(it=(0, 30, 15)))["internal_20"] == D(15)           # order does not matter
    assert calc(marks(it=(12, 12, 12)))["internal_20"] == D(8)           # 4 + 4
    assert calc(marks(it=(30, 30, 0)))["internal_20"] == D(20)
    assert calc(marks(it=(0, 0, 0)))["internal_20"] == D(0)
    r = calc(marks(it=(25, 28, 10)))                                       # 28/3 + 25/3 = 17.666667 (exact 53/3)
    assert r["internal_20"] == D("17.666667") and display2(r["internal_20"]) == "17.67"


def t_every_conversion_to_its_scale():
    r = calc(marks(it=(30, 30, 0), pr=(10, 20), th=(50, 100)))            # practical 10 + 20 = 30 / 40; papers 10 + 20 = 30 / 40
    assert r["practical_40"] == D(30) and r["theory_papers_40"] == D(30)
    assert r["theory_60"] == D(50) and r["total_100"] == D(80)
    r = calc(marks(it=(30, 30, 30), pr=(7, 13), th=(61, 83)))
    assert r["practical_40"] == D(20) and r["theory_papers_40"] == D("28.8")      # (61 + 83) / 5
    assert r["theory_60"] == D("48.8") and r["total_100"] == D("68.8")


def t_theory_pass_boundary_is_exactly_30_of_60():
    # internal 20 (full) + papers 10 = 30 -> pass; papers 9.99.. -> fail
    ok = calc(marks(it=(30, 30, 30), th=(25, 25)))
    assert ok["theory_60"] == D(30) and ok["theory_pass"] is True
    bad = calc(marks(it=(30, 30, 30), th=(25, 24.9)))
    assert bad["theory_60"] < D(30) and bad["theory_pass"] is False and bad["course_pass"] is False
    # exact arithmetic: 29.99999 never rounds up to a pass (decision on the exact value)
    near = calc(marks(it=(30, 30, 30), th=(24.99999, 25)))
    assert near["theory_pass"] is False


def t_practical_pass_boundary_is_exactly_20_of_40():
    ok = calc(marks(pr=(10, 10)))
    assert ok["practical_40"] == D(20) and ok["practical_pass"] is True and ok["course_pass"] is True
    bad = calc(marks(pr=(10, 9.99)))
    assert bad["practical_pass"] is False and bad["course_pass"] is False


def t_a_high_aggregate_never_compensates_a_missed_threshold():
    # practical 19/40 but theory 60/60 -> total 79, still a FAIL
    r = calc(marks(pr=(9.5, 9.5)))
    assert r["total_100"] == D(79) and r["practical_pass"] is False and r["theory_pass"] is True and r["course_pass"] is False
    # theory 29/60 but practical 40/40 -> total 69, still a FAIL
    r = calc(marks(it=(30, 0, 0), th=(95, 0)))                              # internal 10 + papers 19 = 29
    assert r["theory_60"] == D(29) and r["total_100"] == D(69) and r["theory_pass"] is False and r["course_pass"] is False
    # aggregate >= 50 and a failed independent condition
    r = calc(marks(it=(15, 15, 0), pr=(20, 20), th=(0, 0)))                 # theory 10/60, practical 40/40 -> 50
    assert r["total_100"] == D(50) and r["theory_pass"] is False and r["course_pass"] is False


def t_incomplete_marks_give_no_pass_decision():
    r = calc({"it1": 10, "it2": 10, "it3": 10, "pr1": 10, "pr2": 10})       # theory papers not entered yet
    assert r["internal_complete"] and r["practical_complete"] and not r["theory_papers_complete"]
    assert r["practical_pass"] is True and r["theory_pass"] is None and r["course_pass"] is None and r["total_100"] is None
    assert calc({})["course_pass"] is None
    assert calc(marks(it=(None, 10, 10)))["internal_20"] is None


def t_the_practical_raw_maximum_is_configurable():
    m = marks(pr=(25, 25))
    r = calc(m, {"pr1": 50, "pr2": 50})                                     # 25/50 -> 10 each
    assert r["practical_40"] == D(20) and r["practical_pass"] is True
    r = calc(marks(pr=(20, 20)), {"pr1": 20, "pr2": 20})
    assert r["practical_40"] == D(40)
    assert ug_calc.component_specs(D(40))[3]["max_marks"] == D(40) and ug_calc.component_specs()[3]["max_marks"] == D(20)
    try:
        ug_calc.component_specs(D(0))
        assert False
    except ValueError:
        pass


def t_components_are_the_seven_fixed_ones_and_there_is_no_grade():
    specs = ug_calc.component_specs()
    assert [s["code"] for s in specs] == ["it1", "it2", "it3", "pr1", "pr2", "th1", "th2"]
    assert [s["max_marks"] for s in specs] == [D(30)] * 3 + [D(20)] * 2 + [D(100)] * 2
    assert not any(k in calc(marks()) for k in ("grade_letter", "grade_points", "marks_percent"))
    assert ug_calc.THEORY_CODES == ("th1", "th2") and not set(ug_calc.THEORY_CODES) & set(ug_calc.TEACHER_CODES)


TESTS = [
    ("full marks = 100 (theory 60 + practical 40)", t_full_marks_is_100_with_60_theory_and_40_practical),
    ("internal: best two of three tests, each converted to 10", t_best_two_of_three_internal_tests_each_converted_out_of_10),
    ("every conversion (practical to 20 each, theory paper to 20 each)", t_every_conversion_to_its_scale),
    ("theory passing boundary is exactly 30/60", t_theory_pass_boundary_is_exactly_30_of_60),
    ("practical passing boundary is exactly 20/40", t_practical_pass_boundary_is_exactly_20_of_40),
    ("failure despite a high aggregate when either independent threshold is missed", t_a_high_aggregate_never_compensates_a_missed_threshold),
    ("incomplete marks give no pass / fail decision", t_incomplete_marks_give_no_pass_decision),
    ("the practical raw maximum is configurable", t_the_practical_raw_maximum_is_configurable),
    ("fixed components; no letter grade / grade point / percentage", t_components_are_the_seven_fixed_ones_and_there_is_no_grade),
]

if __name__ == "__main__":
    bad = 0
    for name, fn in TESTS:
        try:
            fn()
            print("PASS", name)
        except Exception as exc:  # noqa: BLE001
            bad += 1
            print("FAIL", name, "->", type(exc).__name__, exc)
    print(f"\n{len(TESTS) - bad} passed, {bad} failed")
    sys.exit(1 if bad else 0)
