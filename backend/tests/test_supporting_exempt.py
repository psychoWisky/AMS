"""validate_supporting: LPM and FEES (the exempt departments) may be taken as Supporting even from the student's own Major/Minor department; any other may not. Pure unit test, no DB."""
import uuid

from app.core.classification import ClassificationError, SUPPORTING_EXEMPT_DEPARTMENT_CODES, validate_supporting

lpm, fees, major, minor, other = (uuid.uuid4() for _ in range(5))
exempt = {lpm, fees}


def rejected(course_dept, maj, mnr):
    try:
        validate_supporting(course_dept, exempt, maj, mnr)
    except ClassificationError:
        return True
    return False


def main():
    assert set(SUPPORTING_EXEMPT_DEPARTMENT_CODES) == {"LPM", "FEES"}
    assert not rejected(lpm, lpm, minor)        # LPM Major takes LPM Supporting
    assert not rejected(fees, fees, minor)      # FEES Major takes FEES Supporting
    assert not rejected(fees, major, fees)      # FEES as Minor, FEES Supporting
    assert not rejected(other, major, minor)    # unrelated department
    assert rejected(major, major, minor)        # own Major, not exempt
    assert rejected(minor, major, minor)        # own Minor, not exempt
    assert rejected(None, major, minor)         # no department
    print("test_supporting_exempt: ok")


if __name__ == "__main__":
    main()
