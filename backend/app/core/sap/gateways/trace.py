"""Unique request ids for gateway calls.

BillDesk rejects a repeated `BD-Traceid` (documented: "Requests with identical BD-TraceID within a 24 hour window would fail"; at most 35
alphanumeric characters), so EVERY gateway call - including every retry of a read-only query - gets a FRESH id. The guarded client
(`gateways/client.py`) generates one per attempt, binds it for the duration of the adapter call (`bind`) and logs it in the attempt record; an
adapter that needs it reads `current()`. The id carries no meaning and no secret.
"""
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Iterator, Optional

_current: ContextVar[Optional[str]] = ContextVar("sap_gateway_trace_id", default=None)
MAX_LENGTH = 35


def new_trace_id() -> str:
    """'SAP' + 14-digit UTC timestamp + 18 hex characters = 35 alphanumeric characters (the documented maximum)."""
    return "SAP" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:18]


def current() -> Optional[str]:
    return _current.get()


@contextmanager
def bind(trace_id: str) -> Iterator[str]:
    token = _current.set(trace_id)
    try:
        yield trace_id
    finally:
        _current.reset(token)
