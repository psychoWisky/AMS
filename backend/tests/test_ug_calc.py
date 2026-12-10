"""UG professional-year course calculation (app/core/ug_calc.py): best-two internal, every conversion, the INDEPENDENT pass thresholds (theory 30/60, practical 20/40),
exact boundaries and the configurable practical maximum. Pure - no database. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_ug_calc"""
import sys
from decimal import Decimal as D, Decimal as Decimal_
from fractions import Fraction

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
    assert not any(k in calc(marks()) for k in ("grade_letter", "grade_letters", "letter"))        # numerical only: a UG course never has an alphabetical grade
    assert ug_calc.THEORY_CODES == ("th1", "th2") and not set(ug_calc.THEORY_CODES) & set(ug_calc.TEACHER_CODES)


def t_percentage_and_grade_point_use_the_pg_phd_approach():
    # percentage: half-up to 2 dp from the EXACT total; grade point: percentage / 10 truncated to 3 dp (never rounded up)
    r = calc(marks(it=(29, 29, 0), th=(95, 95)))                          # 19.33333 + 40 + 38 = 97.33333
    assert r["percent"] == D("97.33") and r["grade_point"] == D("9.733")
    assert calc(marks())["percent"] == D("100.00") and calc(marks())["grade_point"] == D("10.000")
    r = calc(marks(it=(30, 30, 0), th=(25, 25)))                          # 20 + 40 + 10 = 70 exactly
    assert (r["percent"], r["grade_point"]) == (D("70.00"), D("7.000"))
    r = calc(marks(it=(30, 30, 0), pr=(20, 20), th=(61.3, 62.2)))        # 20 + 40 + 24.7
    assert (r["percent"], r["grade_point"]) == (D("84.70"), D("8.470"))
    assert ug_calc.percent_of(Fraction(8666, 100) / 1 + Fraction(1, 200)) == D("86.67")        # 86.665 -> half-up 86.67
    assert ug_calc.percent_of(Fraction(86664, 1000)) == D("86.66")
    assert ug_calc.grade_point_of(D("86.67")) == D("8.667") and ug_calc.grade_point_of(D("99.99")) == D("9.999") and ug_calc.grade_point_of(D("45.00")) == D("4.500")
    assert calc(marks(th=(None, 50)))["grade_point"] is None             # nothing is graded until the marks exist


def t_a_failed_course_never_keeps_a_positive_grade_point():
    failing = calc(marks(it=(10, 10, 10), th=(10, 10)))                       # 6.667 + 40 + 4 = 50.667: a 50.67% mark, but theory 10.667 / 60 fails
    assert failing["course_pass"] is False and failing["percent"] == D("50.67") and failing["grade_point"] == D("5.067")      # the calculation alone would give 5.067 ...
    from app.core.ug import outcome_values
    out = {**failing, "status": "F"}                                                                       # ... the stored outcome of an F course has grade point 0
    assert outcome_values(out)["grade_point"] == D(0) and outcome_values(out)["status"] == "F"            # the PG/PhD defect (F keeps marks / 10) is not copied
    assert outcome_values({"status": "F", "total_100": None})["grade_point"] == D(0)                       # absent without authorisation
    assert outcome_values({"status": "P", "total_100": None})["grade_point"] is None and outcome_values({"status": "AB", "total_100": None})["grade_point"] is None


def t_attendance_p_boundary_is_60_percent_and_below():
    st = ug_calc.entry_status
    assert st(60, False, None, True) == "P" and st(Decimal_("60.00"), False, None, True) == "P" and st(0, False, None, True) == "P" and st(59.99, False, None, True) == "P"
    assert st(60.01, False, None, True) == "pass" and st(61, False, None, False) == "F" and st(100, False, None, None) == "pending"
    assert st(60, False, None, False) == "P", "P is never F"


def t_absence_authorised_is_ab_unauthorised_is_f_and_the_p_absence_overlap_is_pending():
    st = ug_calc.entry_status
    assert st(90, True, "authorized", None) == "AB" and st(90, True, "unauthorized", None) == "F" and st(90, True, None, None) == "F"
    # PENDING AVFU CONFIRMATION: attendance 60% or below AND absent is neither P, AB nor F - it is unresolved, whichever kind of absence
    assert ug_calc.P_ABSENCE_PRECEDENCE is None
    assert st(55, True, "authorized", None) == "pending" and st(55, True, "unauthorized", None) == "pending" and st(60, True, "authorized", None) == "pending"
    assert ug_calc.p_absence_conflict(55, True) and ug_calc.p_absence_conflict(60, True) and not ug_calc.p_absence_conflict(60.01, True) and not ug_calc.p_absence_conflict(55, False)
    assert st(55, False, None, True) == "P" and st(90, True, "authorized", None) == "AB"              # ordinary P and ordinary AB are untouched
    old = ug_calc.P_ABSENCE_PRECEDENCE                                                                  # the single configuration point, once AVFU decides
    try:
        ug_calc.P_ABSENCE_PRECEDENCE = "P"
        assert st(55, True, "authorized", None) == "P" and not ug_calc.p_absence_conflict(55, True)
        ug_calc.P_ABSENCE_PRECEDENCE = "absence"
        assert st(55, True, "authorized", None) == "AB" and st(55, True, "unauthorized", None) == "F"
    finally:
        ug_calc.P_ABSENCE_PRECEDENCE = old


def t_the_practical_pass_mark_is_the_teachers_choice():
    pm = {"pr1": 60, "pr2": 60}
    full = dict(it=(30, 30, 30), th=(100, 100))
    assert calc(marks(pr=(30, 30), **full), pm)["practical_pass"] is True            # default pass = half the maximum (20 / 40) - the confirmed rule
    assert calc(marks(pr=(29, 29), **full), pm)["practical_pass"] is False           # 19.333 < 20
    assert calc(marks(pr=(40, 40), **full), pm, practical_pass=40)["practical_pass"] is True          # pass 40 of 60 = 26.667 / 40; 40/60 each = 26.667
    assert calc(marks(pr=(39, 39), **full), pm, practical_pass=40)["practical_pass"] is False
    assert calc(marks(pr=(39, 39), **full), pm, practical_pass=39)["practical_pass"] is True       # exact boundary on the exact value
    assert calc(marks(pr=(12, 12), **full), practical_pass=12)["practical_pass"] is True           # default max 20


def t_coe_conversion_is_exact_to_three_decimals_and_prescribed_only():
    c = ug_calc.convert
    assert c(40, 60, "pr1") == D("13.333") and c(60, 60, "pr2") == D("20.000") and c(0, 60, "pr1") == D("0.000")
    assert c(20, 30, "it1") == D("6.667") and c(30, 30, "it3") == D("10.000")                        # an internal test is converted to 10
    assert c(57, 100, "th1") == D("11.400") and c(100, 100, "th2") == D("20.000")
    assert ug_calc.display3(D("13.333333")) == "13.333" and ug_calc.display3(D("13.3335")) == "13.334"
    for bad in ((61, 60, "pr1"), (-1, 60, "pr1"), (10, 0, "pr1"), (10, 60, "zz9")):
        try:
            c(*bad)
            assert False, bad
        except ValueError:
            pass
    assert ug_calc.CONVERTED_MAX == {"it1": 10, "it2": 10, "it3": 10, "pr1": 20, "pr2": 20, "th1": 20, "th2": 20}      # the prescribed maxima are fixed
    # the conversion facility previews exactly what the calculation does
    r = calc(marks(pr=(40, 40)), {"pr1": 60, "pr2": 60})
    assert r["practical_40"] == D("26.666667") and c(40, 60, "pr1") * 2 == D("26.666")


def t_internal_and_theory_maxima_and_theory_pass_are_the_teachers_choice():
    mx = {"it1": 50, "it2": 50, "it3": 50, "th1": 80, "th2": 80}
    r = calc(marks(it=(50, 25, 0), th=(80, 40)), mx)
    assert r["internal_20"] == D(15) and r["theory_papers_40"] == D(30) and r["theory_60"] == D(45), r      # 10 + 5; 20 + 10
    assert calc(marks(), mx)["internal_20"] == D("12")                                                       # 30/50 -> 6 each (marks above a maximum are refused at entry)
    border = calc(marks(it=(50, 50, 0), th=(40, 0)), mx)                                                   # theory = 20 + 10 = 30 / 60
    assert border["theory_60"] == D(30)
    assert border["theory_pass"] is True and calc(marks(it=(50, 50, 0), th=(40, 0)), mx, theory_pass=D(32))["theory_pass"] is False
    assert calc(marks(it=(50, 50, 0), th=(48, 0)), mx, theory_pass=D(32))["theory_pass"] is True            # 20 + 12 = 32: exactly the chosen mark
    assert calc(marks(it=(30, 30, 0), th=(100, 0)), None, theory_pass=D(0))["theory_pass"] is True           # 0 / unset = the 30 / 60 default (40 >= 30)
    assert calc(marks(it=(0, 0, 0), th=(100, 40)), None, theory_pass=D(0))["theory_pass"] is False           # 28 < 30
    specs = {s["code"]: s["max_marks"] for s in ug_calc.component_specs(D(25), D(50), D(80))}
    assert specs == {"it1": D(50), "it2": D(50), "it3": D(50), "pr1": D(25), "pr2": D(25), "th1": D(80), "th2": D(80)}, specs
    for bad in ((D(20), D(0), D(100)), (D(20), D(30), D(-1))):
        try:
            ug_calc.component_specs(*bad)
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass


TESTS = [
    ("full marks = 100 (theory 60 + practical 40)", t_full_marks_is_100_with_60_theory_and_40_practical),
    ("internal: best two of three tests, each converted to 10", t_best_two_of_three_internal_tests_each_converted_out_of_10),
    ("every conversion (practical to 20 each, theory paper to 20 each)", t_every_conversion_to_its_scale),
    ("theory passing boundary is exactly 30/60", t_theory_pass_boundary_is_exactly_30_of_60),
    ("practical passing boundary is exactly 20/40", t_practical_pass_boundary_is_exactly_20_of_40),
    ("failure despite a high aggregate when either independent threshold is missed", t_a_high_aggregate_never_compensates_a_missed_threshold),
    ("incomplete marks give no pass / fail decision", t_incomplete_marks_give_no_pass_decision),
    ("the practical raw maximum is configurable", t_the_practical_raw_maximum_is_configurable),
    ("fixed components; numerical only (no alphabetical grade)", t_components_are_the_seven_fixed_ones_and_there_is_no_grade),
    ("percentage (half-up, 2 dp) and grade point (percentage / 10 truncated to 3 dp) - the PG/PhD approach", t_percentage_and_grade_point_use_the_pg_phd_approach),
    ("a failed / absent course has grade point 0 - never positive; P / AB have none", t_a_failed_course_never_keeps_a_positive_grade_point),
    ("attendance: 60% and below = P (never F); above 60 is not", t_attendance_p_boundary_is_60_percent_and_below),
    ("absence: authorised = AB, unauthorised = F; the P-and-absence overlap is pending (AVFU)", t_absence_authorised_is_ab_unauthorised_is_f_and_the_p_absence_overlap_is_pending),
    ("the practical pass mark is chosen by the teacher (exact boundary, default 20 / 40)", t_the_practical_pass_mark_is_the_teachers_choice),
    ("CoE conversion: prescribed maxima, 3 decimals (40/60 = 13.333), previews the calculation", t_coe_conversion_is_exact_to_three_decimals_and_prescribed_only),
    ("internal test / theory paper maxima and the theory pass mark are the teacher's choice (exact boundary, defaults kept)", t_internal_and_theory_maxima_and_theory_pass_are_the_teachers_choice),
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
