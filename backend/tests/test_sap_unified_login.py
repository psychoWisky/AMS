"""The single SAP login (`POST /sap/auth/login`): one endpoint for the SAP Administrator, Finance & Accounts and SAP Student portals. The server derives the portal from the
account's role; every failure is the same 401; the three portal-specific logins keep working. Runs on a DISPOSABLE loopback database (tests/sap_harness.py). Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_unified_login"""
from tests.sap_harness import *  # noqa: F401,F403  (creates + verifies the disposable database and points the application at it - must come first)
from tests import sap_harness as H

from app.models.user import UserRole

LOGIN = "/sap/auth/login"


async def _login(key_or_email, password=None):
    email = key_or_email if "@" in key_or_email else H.email(key_or_email)
    return await H.call("POST", LOGIN, None, json={"email": email, "password": password or H.PW})


async def t_each_account_lands_in_its_own_portal_and_the_session_works_there_only():
    await H.mk_user("ul_adm", UserRole.SAP_ADMIN)
    await H.mk_user("ul_fin", UserRole.SAP_FINANCE)
    await H.mk_user("ul_stu", UserRole.STUDENT)
    toks = {}
    for key, portal in (("ul_adm", "admin"), ("ul_fin", "finance"), ("ul_stu", "student")):
        r = await _login(key)
        assert r.status_code == 200, (key, r.status_code, r.text[:200])
        body = r.json()
        assert body["portal"] == portal and body["user"]["portal"] == portal and body["access_token"] and body["refresh_token"], body
        toks[portal] = body["access_token"]
    for portal, tok in toks.items():                                       # the session works in ITS portal ...
        r = await H.call("GET", f"/sap/{portal}/overview", tok)
        assert r.status_code == 200, (portal, r.status_code, r.text[:160])
    for portal, tok in toks.items():                                       # ... and in no other
        for other in ("admin", "finance", "student"):
            if other != portal:
                r = await H.call("GET", f"/sap/{other}/overview", tok)
                assert r.status_code in (401, 403), (portal, other, r.status_code)


async def t_every_failure_is_the_same_401():
    await H.mk_user("ul_off", UserRole.STUDENT)
    await H.sql("update ams_users set is_active = false where email = :e", e=H.email("ul_off"))
    await H.mk_user("ul_lib", UserRole.LIBRARIAN)                          # a staff account with no SAP role
    seen = {}
    for name, (who, pw) in {
        "unknown": ("nobody_ul@example.com", None), "wrong password": ("ul_stu", "WrongPassword-1"), "inactive": ("ul_off", None), "staff without a SAP role": ("ul_lib", None),
    }.items():
        r = await _login(who, pw)
        seen[name] = (r.status_code, r.text)
    assert {v[0] for v in seen.values()} == {401}, seen
    assert len({v[1] for v in seen.values()}) == 1, "the body never says which of the reasons it was"


async def t_a_student_who_also_holds_a_staff_role_gets_the_student_portal():
    await H.mk_user("ul_dual", UserRole.STUDENT)
    uid = await H.scalar("select id from ams_users where email = :e", e=H.email("ul_dual"))
    await H.sql("insert into ams_user_role_assignments (id, user_id, role, department_id, assigned_at) values (gen_random_uuid(), :u, 'LIBRARIAN', null, now())", u=uid)
    r = await _login("ul_dual")
    assert r.status_code == 200 and r.json()["portal"] == "student", r.text[:200]


async def t_a_temporary_password_is_reported_and_the_portal_logins_still_work():
    await H.mk_user("ul_tmp", UserRole.STUDENT, must_change=True)
    r = await _login("ul_tmp")
    assert r.status_code == 200 and r.json()["user"]["must_change_password"] is True and r.json()["portal"] == "student", r.text[:200]
    # the three portal-specific logins are unchanged: right portal 200, wrong portal the same 401, and AMS login still refuses SAP accounts
    for portal, key, want in (("admin", "ul_adm", 200), ("finance", "ul_fin", 200), ("student", "ul_stu", 200), ("student", "ul_adm", 401), ("admin", "ul_stu", 401), ("finance", "ul_adm", 401)):
        r = await H.call("POST", f"/sap/auth/{portal}/login", None, json={"email": H.email(key), "password": H.PW})
        assert r.status_code == want, (portal, key, r.status_code)
    for key in ("ul_adm", "ul_fin"):
        r = await H.call("POST", "/auth/login", None, json={"email": H.email(key), "password": H.PW})
        assert r.status_code in (401, 403) and "cannot sign in to AMS" in r.text, (key, r.status_code, r.text[:160])


async def t_the_login_never_creates_an_ams_session_and_pins_the_session_to_the_portal():
    r = await _login("ul_adm")
    assert r.status_code == 200
    rows = (await H.sql("select scope, active_role_assignment_id is not null from ams_refresh_tokens t join ams_users u on u.id = t.user_id where u.email = :e", e=H.email("ul_adm"))).all()
    assert rows and all(row[0] == "sap" and row[1] for row in rows), rows       # only SAP-scoped sessions, each pinned to a role assignment


TESTS = [
    ("one login: admin / Finance & Accounts / student each land in their own portal; the session works there and nowhere else", t_each_account_lands_in_its_own_portal_and_the_session_works_there_only),
    ("every failure is the same 401 (unknown, wrong password, inactive, staff without a SAP role)", t_every_failure_is_the_same_401),
    ("a student who also holds a staff role gets the student portal", t_a_student_who_also_holds_a_staff_role_gets_the_student_portal),
    ("temporary password is reported; the three portal logins and the AMS refusal are unchanged", t_a_temporary_password_is_reported_and_the_portal_logins_still_work),
    ("the session is SAP-scoped and pinned to a role (no AMS session)", t_the_login_never_creates_an_ams_session_and_pins_the_session_to_the_portal),
]

if __name__ == "__main__":
    entry("SAP single login (/sap/auth/login)", TESTS)
