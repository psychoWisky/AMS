"""DEVELOPMENT/TEST ONLY: controls for the simulated payment gateway.

This router is mounted ONLY when `gateways.simulator_allowed()` is true at import time (ENVIRONMENT != production AND
SAP_PAYMENT_GATEWAY=simulator); in production it does not exist, and application startup refuses the simulator outright. The student
who owns a simulated payment chooses its outcome here, like a payer on a gateway page; the outcome is then DELIVERED as a signed
callback through the same verification path the real gateway uses — which still ends at `gateway_verified`, never `confirmed`."""
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import require_sap_student
from app.core.sap import verification
from app.core.sap.gateways import get_gateway, simulator_allowed
from app.core.sap.gateways.simulator import OUTCOMES, SimulatorGateway
from app.db.base import get_db
from app.models.sap import Payment
from app.models.user import User

router = APIRouter(prefix="/sap/student/dev/simulator", tags=["SAP Simulator (development only)"])


class OutcomeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: str
    deliver: bool = True                       # False = "missing callback" (the outcome is set but never delivered)
    duplicates: int = Field(1, ge=1, le=5)     # deliver the identical callback several times
    bad_signature: bool = False
    amount: Optional[str] = None               # amount mismatch simulation


@router.post("/{ref}/outcome")
async def set_outcome(ref: str, body: OutcomeBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_sap_student)):
    if not simulator_allowed():
        raise HTTPException(404, "Not found.")
    p = (await db.execute(select(Payment).where(Payment.merchant_order_ref == ref[:64], Payment.student_id == user.id, Payment.is_simulated.is_(True)))).scalar_one_or_none()
    if not p:
        raise HTTPException(404, "Simulated payment not found.")
    if body.outcome not in OUTCOMES:
        raise HTTPException(422, "Unknown outcome.")
    gw = get_gateway("simulator")
    assert isinstance(gw, SimulatorGateway)
    gw.set_outcome(ref, body.outcome, amount=Decimal(body.amount) if body.amount else None)
    delivered = []
    if body.deliver:
        payload, headers = gw.build_callback(ref, bad_signature=body.bad_signature)
        for _ in range(body.duplicates):
            try:
                delivered.append((await verification.process_callback(db, "simulator", payload, headers, {}))["outcome"])
            except HTTPException as exc:
                delivered.append(f"http_{exc.status_code}")
    return {"ref": ref, "outcome_set": body.outcome, "delivered": delivered}
