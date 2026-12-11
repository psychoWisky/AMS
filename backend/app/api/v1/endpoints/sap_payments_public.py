"""PUBLIC gateway endpoints (no SAP/AMS token): the server-to-server callback and the browser return.

These are the ONLY SAP routes without a session, and they are allowlisted deliberately in the route-isolation test. They are protected
by the gateway adapter's CRYPTOGRAPHIC verification (callbacks), a hard body-size cap, generic error responses and idempotent
processing. Neither endpoint can confirm a payment: at most they record an event and trigger an authoritative server-side status
query; confirmation is a SAP administrator's separate action. The browser return trusts nothing but the opaque payment reference."""
import re
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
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


# BillDesk ACE SDK with `childWindow: true`: the guide requires the return URL to answer with a page whose onload closes the window (the parent checkout
# page keeps polling the payment status). Nothing in it depends on the payment, and it must not claim an outcome: the same page answers a success, a failure and a
# cancel, and the browser cannot be believed about which. The visible part is for a browser that refuses window.close() (e.g. a tab the script did not open): SAP colours,
# a link back to the student's admission page, and no data from the request. The handler text must stay exactly `window.close();` (a CSP can allow it by its hash).
_ACE_CLOSE_STYLE = ("body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#f4f6fa;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#111827}"
                    ".c{background:#fff;border:1px solid #e5e7eb;border-top:6px solid #0D6E6E;border-radius:16px;padding:28px 32px;max-width:420px;margin:16px;text-align:center;box-shadow:0 1px 3px rgba(0,0,0,.08)}"
                    "h1{font-size:20px;margin:8px 0 6px;color:#0D6E6E}p{margin:0 0 18px;color:#4b5563;font-size:15px;line-height:1.5}"
                    "a{display:inline-block;background:#0D6E6E;color:#fff;text-decoration:none;font-weight:700;padding:11px 22px;border-radius:12px}"
                    "img{height:56px}")


def _ace_close_page() -> str:
    base = settings.SAP_FRONTEND_URL.rstrip("/")
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>AVFU Admission &amp; Payment</title>'
            f"<style>{_ACE_CLOSE_STYLE}</style></head>"
            f'<body onload="window.close();"><div class="c"><img src="{base}/avfu-logo.png" alt="AVFU"><h1>You can close this window</h1>'
            "<p>Return to the AVFU portal. The status of your payment is shown there.</p>"
            f'<a href="{base}/sap/admission">Back to my admission</a></div></body></html>')


async def _return(gateway: str, request: Request, ref: str, db: AsyncSession, close_window: bool = False):
    _rate_limit(request, "return")
    ref = ref if _REF_RE.match(ref or "") else ""
    await verification.handle_return(db, gateway, ref)
    if close_window:
        return HTMLResponse(_ace_close_page(), headers={"Cache-Control": "no-store"})
    target = f"{settings.SAP_FRONTEND_URL.rstrip('/')}/sap/payments/return" + (f"?ref={ref}" if ref else "")
    return RedirectResponse(target, status_code=303)


@router.get("/return/{gateway}")
async def gateway_return(gateway: str, request: Request, ref: str = "", db: AsyncSession = Depends(get_db)):
    return await _return(gateway, request, ref, db)


@router.post("/return/{gateway}")
async def gateway_return_post(gateway: str, request: Request, ref: str = "", db: AsyncSession = Depends(get_db)):
    """The browser comes back from a gateway that returns it with a POST (BillDesk POSTs `transaction_response` / `orderid` to the merchant's `ru`).
    The POSTED BODY IS IGNORED - it is not even read: only the opaque payment reference in the query string (put there by us when the order was
    created) is used, to look the payment up and trigger the AUTHORITATIVE server-side status query. For BillDesk (ACE child window) the answer is a minimal
    page that closes the window; for any other gateway a 303 sends the browser on to the student portal.
    ONLY when the query string carries no usable reference (BillDesk's guide shows some returns without one) is the posted `orderid` read, size-capped,
    and used the same way: purely to find the payment (it equals our own reference). Nothing else in the body is ever read or trusted."""
    if not _REF_RE.match(ref or ""):
        _rate_limit(request, "return-body")
        try:
            posted = parse_qs((await _read_capped(request)).decode("utf-8", "ignore"), max_num_fields=50).get("orderid", [""])[0]
        except (ValueError, HTTPException):
            posted = ""
        ref = posted
    return await _return(gateway, request, ref, db, close_window=gateway == "billdesk")
