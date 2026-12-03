"""Demo data must never reach the live database (docs/DEMO_DATA.md).

`DEMO_EMAILS` are the fixed accounts created by `scripts/demo_data.py`. Safety net: in production those accounts cannot
log in, even if their rows were ever copied over by mistake (the login answers exactly like a wrong password)."""
from app.core.config import settings

DEMO_KEYS = ("hod", "ma", "faculty2", "incharge", "dpgs", "coe", "registrar", "vc", "phd", "master1", "master2", "master3", "ug")
DEMO_EMAILS = frozenset(f"demo.{k}@avfu.ac.in" for k in DEMO_KEYS)


def is_blocked_demo_login(email: str) -> bool:
    return settings.ENVIRONMENT.strip().lower() == "production" and (email or "").strip().lower() in DEMO_EMAILS
