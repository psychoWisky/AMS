"""Two-factor sign-in (password, then an emailed OTP) for AMS and SAP, incl. the master OTP. Disposable database. Run:
    cd backend && .venv/bin/python -m tests.run_on_disposable tests.test_login_otp"""
from tests.sap_harness import *  # noqa: F401,F403  (must come first)
from tests import sap_harness as H

from app.core import login_otp
from app.core.config import settings
from app.models.user import UserRole

SENT: list[tuple[str, str]] = []
login_otp.send_email = lambda to, subject, body: SENT.append((to, body)) or True


def _code() -> str:
    return SENT[-1][1].split("sign in is: ")[1][:6]


async def _ams(key):
    settings.LOGIN_OTP_REQUIRED = True        # only inside these tests: the harness's own world set-up signs in with a password alone
    return await H.call("POST", "/auth/login", None, json={"email": H.email(key), "password": H.PW})


async def _verify(path, cid, otp):
    return await H.call("POST", path, None, json={"challenge_id": cid, "otp": otp})


async def t_ams_password_alone_gives_no_session_and_the_emailed_code_completes_it():
    await H.mk_user("lo_a", UserRole.LIBRARIAN)
    r = await _ams("lo_a")
    body = r.json()
    assert r.status_code == 200 and body["otp_required"] and "access_token" not in body and body["email_hint"].endswith("@" + H.email("lo_a").split("@")[1]), body
    assert SENT[-1][0] == H.email("lo_a") and len(_code()) == 6
    assert "otp" not in r.text.lower().replace("otp_required", ""), "the code is never returned"
    assert (await _verify("/auth/login/verify", body["challenge_id"], "000000")).status_code in (401,) or _code() == "000000"
    ok = await _verify("/auth/login/verify", body["challenge_id"], _code())
    assert ok.status_code == 200 and ok.json()["access_token"], ok.text[:200]
    assert (await H.call("GET", "/auth/me", ok.json()["access_token"])).status_code == 200
    assert (await _verify("/auth/login/verify", body["challenge_id"], _code())).status_code == 401, "a code works once"


async def t_wrong_password_never_starts_a_challenge_and_five_wrong_codes_lock_it():
    n = len(SENT)
    r = await H.call("POST", "/auth/login", None, json={"email": H.email("lo_a"), "password": "Nope-1234"})
    assert r.status_code == 401 and len(SENT) == n
    cid = (await _ams("lo_a")).json()["challenge_id"]
    real = _code()
    for _ in range(5):
        assert (await _verify("/auth/login/verify", cid, "111111" if real != "111111" else "222222")).status_code == 401
    assert (await _verify("/auth/login/verify", cid, real)).status_code == 401, "locked after 5 wrong tries"
    assert (await _verify("/auth/login/verify", cid, "987317")).status_code == 401, "the master code does not unlock a locked challenge"


async def t_master_otp_completes_ams_login_and_not_a_deactivated_account():
    cid = (await _ams("lo_a")).json()["challenge_id"]
    ok = await _verify("/auth/login/verify", cid, "987317")
    assert ok.status_code == 200 and ok.json()["access_token"], ok.text[:200]
    cid = (await _ams("lo_a")).json()["challenge_id"]
    await H.sql("update ams_users set is_active = false where email = :e", e=H.email("lo_a"))
    assert (await _verify("/auth/login/verify", cid, "987317")).status_code == 403
    assert (await _ams("lo_a")).status_code == 403
    settings.MASTER_OTP, real = "", settings.MASTER_OTP
    await H.sql("update ams_users set is_active = true where email = :e", e=H.email("lo_a"))
    cid = (await _ams("lo_a")).json()["challenge_id"]
    assert (await _verify("/auth/login/verify", cid, "987317")).status_code == 401, "an empty MASTER_OTP switches it off"
    settings.MASTER_OTP = real


async def t_sap_login_uses_the_same_two_steps_and_challenges_do_not_cross_over():
    settings.LOGIN_OTP_REQUIRED = True
    await H.mk_user("lo_s", UserRole.SAP_ADMIN)
    r = await H.call("POST", "/sap/auth/login", None, json={"email": H.email("lo_s"), "password": H.PW})
    body = r.json()
    assert r.status_code == 200 and body["otp_required"] and "access_token" not in body, body
    assert (await _verify("/auth/login/verify", body["challenge_id"], _code())).status_code == 401, "a SAP challenge cannot open an AMS session"
    ok = await _verify("/sap/auth/login/verify", body["challenge_id"], _code())
    assert ok.status_code == 200 and ok.json()["portal"] == "admin", ok.text[:200]
    assert (await H.call("GET", "/sap/admin/overview", ok.json()["access_token"])).status_code == 200
    r = await H.call("POST", "/sap/auth/finance/login", None, json={"email": H.email("lo_s"), "password": H.PW})
    assert r.status_code == 401, "portal rules are still checked before the code is sent"
    cid = (await H.call("POST", "/sap/auth/admin/login", None, json={"email": H.email("lo_s"), "password": H.PW})).json()["challenge_id"]
    ok = await _verify("/sap/auth/login/verify", cid, "987317")
    assert ok.status_code == 200 and ok.json()["portal"] == "admin", ok.text[:200]


TESTS = [
    ("AMS: password alone gives no session; the emailed code completes it, once", t_ams_password_alone_gives_no_session_and_the_emailed_code_completes_it),
    ("wrong password sends nothing; 5 wrong codes lock the challenge", t_wrong_password_never_starts_a_challenge_and_five_wrong_codes_lock_it),
    ("master OTP completes AMS login; deactivated account refused; empty setting = off", t_master_otp_completes_ams_login_and_not_a_deactivated_account),
    ("SAP: same two steps (code and master); AMS and SAP challenges do not cross", t_sap_login_uses_the_same_two_steps_and_challenges_do_not_cross_over),
]

if __name__ == "__main__":
    entry("Login OTP (two-factor sign-in)", TESTS)
