"""Pure safety checks for the SAP Phase 2 test harness (no database access, so they are themselves testable without one).

The harness must never run its tests against the ordinary development database or any remote host. It therefore (1) builds a DEDICATED
disposable database per test process, named `ams_sap_test_<tag>`, and (2) refuses to proceed unless the effective connection target
passes `assert_safe_target`. Nothing here trusts `.env`: a `.env` that points at `ams_db` or a remote host is not a valid test target."""
import socket
from urllib.parse import urlparse

LOOPBACK_ADDRESSES = ("127.0.0.1", "::1")
TEST_DB_PREFIX = "ams_sap_test_"
FORBIDDEN_DATABASES = ("ams_db", "postgres", "template0", "template1")


class TargetRefused(RuntimeError):
    """The database target is not an acceptable (loopback, dedicated test) database."""


def resolves_only_to_loopback(host: str, port: int | None = 5432) -> bool:
    try:
        addrs = {a[4][0] for a in socket.getaddrinfo(host, port or 5432)}
    except OSError:
        return False
    return bool(addrs) and all(a in LOOPBACK_ADDRESSES for a in addrs)


def database_name_of(url: str) -> str:
    return (urlparse(url).path or "").lstrip("/")


def assert_loopback(url: str) -> None:
    u = urlparse(url)
    if not u.hostname or not resolves_only_to_loopback(u.hostname, u.port):
        raise TargetRefused(f"Refusing to use database host {u.hostname!r}: it does not resolve only to a loopback address.")


def assert_safe_target(url: str, *, prefix: str = TEST_DB_PREFIX) -> str:
    """The effective connection target of a test run: loopback host AND a dedicated test database (never ams_db, never a system DB).
    Returns the database name."""
    assert_loopback(url)
    name = database_name_of(url)
    if not name or name in FORBIDDEN_DATABASES or not name.startswith(prefix) or len(name) <= len(prefix):
        raise TargetRefused(f"Refusing to run tests against database {name!r}: only a dedicated disposable database named {prefix}<tag> is allowed.")
    return name


def assert_safe_template(url: str) -> str:
    """The database whose SCHEMA is cloned for the test database: must be on loopback (it is only read as a template)."""
    assert_loopback(url)
    name = database_name_of(url)
    if not name or name.startswith("template") or name == "postgres":
        raise TargetRefused(f"Refusing to clone from {name!r}.")
    return name
