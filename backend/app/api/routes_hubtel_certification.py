"""The probe Hubtel's certification tool asks for: how many times an order was fulfilled.

GET /hubtel/certification/orders/<ClientReference> -> {"fulfilments": n, "status": "..."}.

Hubtel sends a callback, then the same one again, then a stale "pending" after the
final result, and checks here that the order was fulfilled exactly once. ``fulfilments``
is a real count -- the number of "payment.completed" entries in the audit log for that
reference, one of which is written each time a payment is actually granted -- not a
restatement of ``status``, so a double grant would show as 2.

Switched off by default (Settings -> Payments -> Hubtel certification probe) and meant
to be on only while the certification runs: off, it answers 404 as if it didn't exist.
It reveals only a count and a status for a reference the caller already holds -- no
names, emails or amounts."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import app_settings
from app.api.deps import get_db
from app.api.rate_limit import enforce
from app.db.models import AuditLog, Payment

router = APIRouter(tags=["payments"])


def fulfilments_of(db: Session, payment: Payment) -> int:
    """How many times this payment was fulfilled: its "payment.completed" audit entries."""

    rows = db.execute(
        select(AuditLog.detail).where(AuditLog.action == "payment.completed")
    ).scalars()
    return sum(1 for detail in rows if isinstance(detail, dict) and detail.get("reference") == payment.client_reference)


@router.get("/hubtel/certification/orders/{reference}")
def certification_order(reference: str, request: Request, db: Session = Depends(get_db)) -> dict:
    if not app_settings.get_value(db, "hubtel_certification_probe"):
        raise HTTPException(status_code=404, detail="Not found")
    enforce(request, "hubtel_certification_probe", 120, 60)
    payment = db.execute(select(Payment).where(Payment.client_reference == reference)).scalar_one_or_none()
    if payment is None:
        raise HTTPException(status_code=404, detail="Not found")
    return {"fulfilments": fulfilments_of(db, payment), "status": payment.status}
