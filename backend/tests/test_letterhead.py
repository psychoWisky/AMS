"""The printed faculty line comes from Program.faculty, never from a hard-coded name. Pure unit test, no database. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_letterhead
"""
from types import SimpleNamespace as P

from app.core.letterhead import faculty_line

assert faculty_line(P(faculty="Veterinary")) == "Faculty of Veterinary Science"
assert faculty_line(P(faculty="Fishery")) == "Faculty of Fishery Science"
assert faculty_line(P(faculty=None)) is None, "an unset faculty is shown as a dash, never guessed"
assert faculty_line(P(faculty="Dairy")) is None
assert faculty_line(None) is None
print("4 passed, 0 failed")
