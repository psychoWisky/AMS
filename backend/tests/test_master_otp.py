"""Master OTP switch (app/core/master_otp.py) — no database needed:  cd backend && .venv/bin/python -m tests.test_master_otp"""
from app.core.config import settings
from app.core.master_otp import is_master_otp

assert is_master_otp("987317") and is_master_otp(" 987317 ") and not is_master_otp("987318") and not is_master_otp("") and not is_master_otp(None)
real = settings.MASTER_OTP
settings.MASTER_OTP = ""
assert not is_master_otp("987317") and not is_master_otp(""), "an empty MASTER_OTP switches the master code off"
settings.MASTER_OTP = "555555"
assert is_master_otp("555555") and not is_master_otp("987317"), "the code comes from settings"
settings.MASTER_OTP = real
print("3 passed, 0 failed")
