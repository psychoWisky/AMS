import os

os.environ.setdefault("LOGIN_OTP_REQUIRED", "false")   # the suites sign in with a password only; tests.test_login_otp switches it on
