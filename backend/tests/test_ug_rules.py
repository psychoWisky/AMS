"""UG academic rules (app/core/ug_rules.py): the P / F / AB outcomes of a professional year, the F limits (1st year 3, later years 2), supplementary (Revised) and Make-up
examinations, whole-year repetition, the confirmed mixed P/F case, progression, the latest-result rule, the professional-year GPA and the CGPA. Pure - no database. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_ug_rules"""
import sys
from decimal import Decimal as D

from app.core import ug_rules as R

_n = [0]


def a(cal, course, status, sheet="new"):
    _n[0] += 1
    return {"cal": cal, "finalized": _n[0], "course_id": course, "status": status, "sheet_type": sheet}


def kinds(state):
    return sorted((o["kind"], o["course_id"]) for o in state["obligations"])


def t_f_limits_first_year_3_later_years_2():
    assert (R.f_limit(1), R.f_limit(2), R.f_limit(3), R.f_limit(4)) == (3, 2, 2, 2)
    f = lambda n: [a(1, f"c{i}", "F") for i in range(n)] + [a(1, "ok", "pass")]
    assert R.evaluate_year(1, f(3))["outcome"] == "withheld" and kinds(R.evaluate_year(1, f(3))) == [("supplementary", "c0"), ("supplementary", "c1"), ("supplementary", "c2")]
    assert R.evaluate_year(1, f(4))["outcome"] == "repeat_year"
    for y in (2, 3, 4):
        assert R.evaluate_year(y, f(2))["outcome"] == "withheld" and R.evaluate_year(y, f(3))["outcome"] == "repeat_year", y
    assert kinds(R.evaluate_year(2, f(3)))[0] == ("repeat_year", None) and not any(o["kind"] == "supplementary" for o in R.evaluate_year(2, f(3))["obligations"])


def t_p_is_a_separate_obligation_and_never_counts_towards_the_f_limit():
    # 3 P + 2 F in the 2nd year: the F limit (2) is not exceeded - P does not count
    st = R.evaluate_year(2, [a(1, "p1", "P"), a(1, "p2", "P"), a(1, "p3", "P"), a(1, "f1", "F"), a(1, "f2", "F")])
    assert st["f_count"] == 2 and st["outcome"] == "withheld" and not st["progression_allowed"]
    assert kinds(st) == [("repeat_course", "p1"), ("repeat_course", "p2"), ("repeat_course", "p3"), ("supplementary", "f1"), ("supplementary", "f2")]
    only_p = R.evaluate_year(1, [a(1, "p", "P"), a(1, "x", "pass")])
    assert only_p["outcome"] == "withheld" and kinds(only_p) == [("repeat_course", "p")] and not only_p["progression_allowed"]      # P blocks progression


def t_ab_is_not_an_f_and_a_failed_make_up_becomes_f_under_the_f_rules():
    st = R.evaluate_year(2, [a(1, "f1", "F"), a(1, "f2", "F"), a(1, "ab", "AB")])
    assert st["f_count"] == 2 and st["outcome"] == "withheld" and ("make_up", "ab") in kinds(st), "AB is not counted: 2 F + 1 AB is within the limit of 2"
    assert R.may_take(st, "ab") == "make_up" and R.may_take(st, "f1") == "revised"
    failed = R.evaluate_year(2, [a(1, "f1", "F"), a(1, "f2", "F"), a(1, "ab", "AB"), a(1, "ab", "F", "make_up")])
    assert failed["f_count"] == 3 and failed["outcome"] == "repeat_year", "the failed make-up is an F: 3 > 2"
    first = R.evaluate_year(1, [a(1, "ab", "AB"), a(1, "ab", "F", "make_up"), a(1, "x", "pass")])
    assert first["outcome"] == "withheld" and kinds(first) == [("supplementary", "ab")], "within the limit the F from a make-up gets a supplementary examination"
    cleared = R.evaluate_year(1, [a(1, "ab", "AB"), a(1, "ab", "pass", "make_up"), a(1, "x", "pass")])
    assert cleared["outcome"] == "pass" and cleared["progression_allowed"]


def t_supplementary_pass_clears_and_one_failure_repeats_the_whole_year():
    base = [a(1, "f1", "F"), a(1, "f2", "F"), a(1, "f3", "F"), a(1, "ok", "pass")]
    assert R.may_take(R.evaluate_year(1, base), "f2") == "revised"
    all_pass = base + [a(1, c, "pass", "revised") for c in ("f1", "f2", "f3")]
    s = R.evaluate_year(1, all_pass)
    assert s["outcome"] == "pass" and s["progression_allowed"] and s["obligations"] == [] and s["f_count"] == 0
    one_fail = base + [a(1, "f1", "pass", "revised"), a(1, "f2", "pass", "revised"), a(1, "f3", "F", "revised")]
    s = R.evaluate_year(1, one_fail)
    assert s["outcome"] == "repeat_year" and not s["progression_allowed"] and kinds(s) == [("repeat_year", None)]
    assert R.may_take(s, "f3") is None, "no second supplementary examination: the year is repeated"
    partial = base + [a(1, "f1", "pass", "revised")]
    assert R.evaluate_year(1, partial)["outcome"] == "withheld"                          # the others are still owed


def t_the_confirmed_mixed_p_f_case():
    """P in one course and F in three courses in the 1st year: supplementary examinations for the three F courses AND a P-only repeat; any failed supplementary = the whole year."""
    base = [a(1, "p", "P"), a(1, "f1", "F"), a(1, "f2", "F"), a(1, "f3", "F"), a(1, "ok", "pass")]
    s = R.evaluate_year(1, base)
    assert s["outcome"] == "withheld" and kinds(s) == [("repeat_course", "p"), ("supplementary", "f1"), ("supplementary", "f2"), ("supplementary", "f3")]
    assert R.enrolment_scope(s) == {"p"}, "only the P course is repeated with the next batch, not the whole year"
    s = R.evaluate_year(1, base + [a(1, c, "pass", "revised") for c in ("f1", "f2", "f3")])
    assert s["outcome"] == "withheld" and kinds(s) == [("repeat_course", "p")] and not s["progression_allowed"]      # supplementaries passed: only the P course remains
    s = R.evaluate_year(1, base + [a(1, "f1", "pass", "revised"), a(1, "f2", "pass", "revised"), a(1, "f3", "F", "revised")])
    assert s["outcome"] == "repeat_year" and R.enrolment_scope(s) == "all" and ("repeat_course", "p") in kinds(s) and ("repeat_year", None) in kinds(s)   # both obligations are recorded


def t_p_repeat_with_the_next_batch_clears_only_that_course_and_keeps_history():
    cal1, cal2 = 1, 2
    s1 = [a(cal1, "p", "P"), a(cal1, "x", "pass"), a(cal1, "y", "pass")]
    state1 = R.evaluate_year(1, s1)
    assert R.enrolment_scope(state1) == {"p"}
    s2 = s1 + [a(cal2, "p", "pass")]                                                      # the repeat attempt with the next batch
    state2 = R.evaluate_year(1, s2)
    assert state2["outcome"] == "pass" and state2["progression_allowed"]
    assert state2["chain"]["p"]["cal"] == cal2 and state2["chain"]["x"]["cal"] == cal1, "x and y are NOT repeated: only the P course took a second attempt"
    assert len(s2) == 4, "the original P attempt is still in the history"
    again = R.evaluate_year(1, s1 + [a(cal2, "p", "P")])                                  # P again in the repeat: still owed
    assert again["outcome"] == "withheld" and kinds(again) == [("repeat_course", "p")]
    fail = R.evaluate_year(1, s1 + [a(cal2, "p", "F")])
    assert fail["outcome"] == "withheld" and kinds(fail) == [("supplementary", "p")], "an F in the repeat follows the F rules"


def t_whole_year_repeat_starts_a_fresh_chain_in_the_next_academic_year():
    y1 = [a(1, "a", "F"), a(1, "b", "F"), a(1, "c", "F"), a(1, "d", "F"), a(1, "e", "pass")]
    assert R.evaluate_year(1, y1)["outcome"] == "repeat_year"
    again = R.evaluate_year(1, y1 + [a(2, c, "pass") for c in "abcde"])
    assert again["outcome"] == "pass" and all(v["cal"] == 2 for v in again["chain"].values()), "every course comes from the repeated year; the failed year stays history"
    partial = R.evaluate_year(1, y1 + [a(2, "a", "pass")])
    assert partial["chain"].keys() == {"a"}, "a fresh chain: only what the repeat year has so far"
    assert partial["outcome"] == "withheld" and not partial["progression_allowed"] and sorted(o["course_id"] for o in partial["obligations"]) == list("bcde"), "the other courses are still to be repeated"
    assert R.enrolment_scope(partial) == set("bcde")
    assert R.enrolment_scope(R.evaluate_year(1, [])) == "all" and R.evaluate_year(1, [])["outcome"] == "none" and R.evaluate_year(1, [])["progression_allowed"]
    assert R.enrolment_scope(R.evaluate_year(1, [a(1, "x", "pass")])) == set(), "a student who passed the year owes nothing to the next batch"


def t_mixed_p_f_passed_supplementaries_clear_only_the_f_courses():
    first = [a(1, "p", "P"), a(1, "f1", "F"), a(1, "f2", "F"), a(1, "f3", "F")]
    cleared = R.evaluate_year(1, first + [a(1, c, "pass", "revised") for c in ("f1", "f2", "f3")])
    assert cleared["outcome"] == "withheld" and cleared["f_count"] == 0 and [(o["kind"], o["course_id"]) for o in cleared["obligations"]] == [("repeat_course", "p")] and not cleared["progression_allowed"]
    assert {c: v["status"] for c, v in cleared["chain"].items()} == {"p": "P", "f1": "pass", "f2": "pass", "f3": "pass"}, "the F is gone from the current result"
    failed = R.evaluate_year(1, first + [a(1, "f1", "pass", "revised"), a(1, "f2", "pass", "revised"), a(1, "f3", "F", "revised")])
    assert failed["outcome"] == "repeat_year" and R.enrolment_scope(failed) == "all"
    done = R.evaluate_year(1, first + [a(1, c, "pass", "revised") for c in ("f1", "f2", "f3")] + [a(2, "p", "pass")])
    assert done["outcome"] == "pass" and done["progression_allowed"] and done["obligations"] == [], "repeating the P course clears it"
    assert R.enrolment_scope(cleared) == {"p"}, "the next batch gets ONLY the P course"


def t_the_latest_approved_result_controls_but_nothing_is_lost():
    hist = [a(1, "c", "F"), a(1, "c", "pass", "revised")]
    s = R.evaluate_year(1, hist)
    assert s["chain"]["c"]["sheet_type"] == "revised" and s["chain"]["c"]["status"] == "pass" and len(hist) == 2
    s = R.evaluate_year(1, [a(1, "c", "AB"), a(1, "c", "F", "make_up"), a(1, "c", "pass", "revised")])
    assert s["outcome"] == "pass", "AB -> failed make-up (F) -> passed supplementary: the latest controls"


def t_year_gpa_is_credit_weighted_and_cgpa_is_a_simple_average():
    lines = [{"credits": 3, "grade_point": D("9.733")}, {"credits": 1, "grade_point": D("8.400")}, {"credits": 2, "grade_point": D("8.470")}]
    gpa = R.year_gpa(lines)
    assert gpa == D("9.089833") and R.show3(gpa) == "9.089", gpa             # (29.199 + 8.4 + 16.94) / 6 = 9.089833 -> shown truncated, not rounded
    assert R.year_gpa([{"credits": 2, "grade_point": D("10")}, {"credits": 2, "grade_point": D("8")}]) == D("9.000000")
    assert R.year_gpa([]) is None and R.year_gpa([{"credits": 0, "grade_point": D("9")}]) is None
    assert R.cgpa([D("8.504333")]) is None, "no CGPA before the second professional year (as the first PG/PhD semester)"
    assert R.cgpa([D("8.504333"), D("8.166666")]) == D("8.335499") and R.show3(R.cgpa([D("8.504333"), D("8.166666")])) == "8.335"
    # simple average of the GPAs, NOT credit-weighted: 3 credits at 10.0 and 9 credits at 6.0 in different years
    assert R.cgpa([D("10"), D("6")]) == D("8.000000")
    assert R.gpa_applicable("pass") and not R.gpa_applicable("withheld") and not R.gpa_applicable("repeat_year")


TESTS = [
    ("F limits: 1st year 3, later years 2; more = the whole year is repeated", t_f_limits_first_year_3_later_years_2),
    ("P is a separate obligation, never counted in the F limit, and blocks progression", t_p_is_a_separate_obligation_and_never_counts_towards_the_f_limit),
    ("AB is not an F; a failed make-up becomes F and follows the F rules", t_ab_is_not_an_f_and_a_failed_make_up_becomes_f_under_the_f_rules),
    ("supplementary: all passed = clear; one failed = the whole year", t_supplementary_pass_clears_and_one_failure_repeats_the_whole_year),
    ("the confirmed mixed P / F case (1st year: P + 3 F)", t_the_confirmed_mixed_p_f_case),
    ("P repeat with the next batch clears only that course; history kept", t_p_repeat_with_the_next_batch_clears_only_that_course_and_keeps_history),
    ("whole-year repeat starts a fresh chain; passed year owes nothing", t_whole_year_repeat_starts_a_fresh_chain_in_the_next_academic_year),
    ("mixed P + F: passed supplementaries clear only the F courses; a failed one repeats the year; repeating P clears P", t_mixed_p_f_passed_supplementaries_clear_only_the_f_courses),
    ("the latest approved result controls; nothing is lost", t_the_latest_approved_result_controls_but_nothing_is_lost),
    ("year GPA is credit-weighted; CGPA is the simple average (3 dp truncated display)", t_year_gpa_is_credit_weighted_and_cgpa_is_a_simple_average),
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
