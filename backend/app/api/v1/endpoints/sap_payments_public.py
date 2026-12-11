"""PUBLIC gateway endpoints (no SAP/AMS token): the server-to-server callback and the browser return.

These are the ONLY SAP routes without a session, and they are allowlisted deliberately in the route-isolation test. They are protected
by the gateway adapter's CRYPTOGRAPHIC verification (callbacks), a hard body-size cap, generic error responses and idempotent
processing. Neither endpoint can confirm a payment: at most they record an event and trigger an authoritative server-side status
query; confirmation is a SAP administrator's separate action. The browser return trusts nothing but the opaque payment reference."""
import re
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.sap import verification
from app.core.sap.ratelimit import public_limiter
from app.db.base import get_db

router = APIRouter(prefix="/sap/payments", tags=["SAP Payments (gateway, public)"])

_REF_RE = re.compile(r"^[A-Za-z0-9\-]{1,64}$")


async def _read_capped(request: Request) -> bytes:
    cap = settings.SAP_CALLBACK_MAX_BYTES
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > cap:
        raise HTTPException(413, "Payload too large.")
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > cap:
            raise HTTPException(413, "Payload too large.")
    return body


def _rate_limit(request: Request, route: str) -> None:
    """Per-client-address cap on the unauthenticated endpoints (in-process; see app.core.sap.ratelimit for its stated limits)."""
    host = request.client.host if request.client else "unknown"
    if not public_limiter.allow(f"{route}:{host}", settings.SAP_PUBLIC_RATE_LIMIT_PER_MINUTE):
        raise HTTPException(429, "Too many requests.", headers={"Retry-After": "60"})


@router.post("/callback/{gateway}")
async def gateway_callback(gateway: str, request: Request, db: AsyncSession = Depends(get_db)):
    _rate_limit(request, "callback")
    body = await _read_capped(request)
    result = await verification.process_callback(db, gateway, body, {k.lower(): v for k, v in request.headers.items()}, dict(request.query_params))
    return {"received": True, "outcome": result["outcome"]}


async def _return(gateway: str, request: Request, ref: str, db: AsyncSession) -> RedirectResponse:
    _rate_limit(request, "return")
    ref = ref if _REF_RE.match(ref or "") else ""
    await verification.handle_return(db, gateway, ref)
    target = f"{settings.SAP_FRONTEND_URL.rstrip('/')}/sap/payments/return" + (f"?ref={ref}" if ref else "")
    return RedirectResponse(target, status_code=303)


@router.get("/return/{gateway}")
async def gateway_return(gateway: str, request: Request, ref: str = "", db: AsyncSession = Depends(get_db)):
    return await _return(gateway, request, ref, db)


@router.post("/return/{gateway}")
async def gateway_return_post(gateway: str, request: Request, ref: str = "", db: AsyncSession = Depends(get_db)):
    """The browser comes back from a gateway that returns it with a POST (BillDesk POSTs `transaction_response` / `orderid` to the merchant's `ru`).
    The POSTED BODY IS IGNORED - it is not even read: only the opaque payment reference in the query string (put there by us when the order was
    created) is used, to look the payment up and trigger the AUTHORITATIVE server-side status query. 303 sends the browser on to the student portal.
    ONLY when the query string carries no usable reference (BillDesk's guide shows some returns without one) is the posted `orderid` read, size-capped,
    and used the same way: purely to find the payment (it equals our own reference). Nothing else in the body is ever read or trusted."""
    if not _REF_RE.match(ref or ""):
        _rate_limit(request, "return-body")
        try:
            posted = parse_qs((await _read_capped(request)).decode("utf-8", "ignore"), max_num_fields=50).get("orderid", [""])[0]
        except (ValueError, HTTPException):
            posted = ""
        ref = posted
    return await _return(gateway, request, ref, db)
