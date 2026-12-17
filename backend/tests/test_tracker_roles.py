"""A named holder only sees the item under the role it belongs to. Pure unit test, no DB. Run: cd backend && ./.venv/Scripts/python.exe -m tests.test_tracker_roles"""
import uuid
from types import SimpleNamespace as N

from app.api.v1.endpoints.requests import _Ctx
from app.core import request_tracker as rt
from app.models.user import UserRole

me, dept = uuid.uuid4(), uuid.uuid4()


def holds(role, t):
    return _Ctx(N(id=me, active_role=role, active_department_id=dept), {}, set()).holds(t)


def tracked():
    return rt.Tracked("revision", "Revised Request", "1", "x", None, me, "", None)


# HOD-initiated revision returned for changes: HOD only, not the same person's Faculty role.
t = tracked(); t.holder_users.add(me); t.holder_user_roles = rt._revision_initiator_roles("hod")
assert holds(UserRole.HOD, t) and not holds(UserRole.FACULTY, t)
# Major-advisor-initiated: Faculty only.
t.holder_user_roles = rt._revision_initiator_roles("major_advisor")
assert holds(UserRole.FACULTY, t) and not holds(UserRole.HOD, t)
# Student-initiated: the student role only.
t.holder_user_roles = rt._revision_initiator_roles("student")
assert holds(UserRole.STUDENT, t) and not holds(UserRole.FACULTY, t)
# A plain HOD-stage item (role token) never reaches the same person's Faculty role.
h = tracked(); h.holder_roles.add(rt.HOD); h.department_id = dept
assert holds(UserRole.HOD, h) and not holds(UserRole.FACULTY, h)
# Any item held by a named person (Major Advisor, committee member, teacher) is Faculty-only after _finish; a student-held one is Student-only.
f = tracked(); f.student_id = uuid.uuid4(); f.holder_users.add(me); rt._finish(f)
assert holds(UserRole.FACULTY, f) and not holds(UserRole.HOD, f)
s = tracked(); s.student_id = me; s.holder_users.add(me); rt._finish(s)
assert holds(UserRole.STUDENT, s) and not holds(UserRole.FACULTY, s)
print("test_tracker_roles: ok")
