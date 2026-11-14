"""Page panel: the owner's flags for fake-order creators — /api/page/flags/*.

A flag silences the bot for one customer of THIS Page for the chosen days (see
customers/services/flag_service). The owner can see, add and remove flags here.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from math import ceil

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.integrations import customer_behavior
from app.modules.customers.services import flag_service
from app.modules.ops.services import qa_access

router = APIRouter(prefix="/api/page/flags", tags=["page-flags"])


class FlagBody(BaseModel):
    order_id: uuid.UUID | None = None          # flag the customer of this order
    psid: str | None = Field(None, max_length=100)   # or by Messenger id (a customer who never ordered)
    days: int = Field(..., ge=flag_service.MIN_DAYS, le=flag_service.MAX_DAYS)
    note: str | None = Field(None, max_length=200)


def _serialize(row: models.FlaggedCustomer) -> dict:
    auto = row.source == "auto"
    left = None if auto else max(0, ceil((row.ends_at - datetime.utcnow()).total_seconds() / 86400))
    return {
        "id": str(row.id),
        "customer_name": row.customer_name,
        "phone": f"••••{row.phone_last4}" if row.phone_last4 else None,
        "customer_id_tail": row.psid[-6:],
        "address": row.address,
        "note": row.note,
        "source": row.source,
        "days_left": left,
        "flagged_at": row.flagged_at.isoformat() + "Z",
        "ends_at": None if auto else row.ends_at.isoformat() + "Z",
        "blocked_attempts": row.blocked_attempts or 0,
    }


@router.post("")
def flag_customer(body: FlagBody, request: Request, page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    qa_access.guard_test_target(request, db, page_id=page.id, order_id=body.order_id, psid=body.psid)
    try:
        row = flag_service.flag(db, page.id, days=body.days, note=body.note, order_id=body.order_id, psid=body.psid)
    except flag_service.FlagError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    customer_behavior.forget(page.id, row.psid)   # start clean when the flag ends
    return ok(_serialize(row), f"Customer flagged for {body.days} day(s). The bot will not reply to them.")


@router.get("")
def list_flags(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    rows = [r for r in flag_service.list_active(db, page.id) if r.source != "handoff"]
    restricted = flag_service.auto_count(db, page.id)
    return ok({"items": [_serialize(r) for r in rows], "count": len(rows),
               "restricted_count": restricted, "restricted_limit": flag_service.AUTO_LIMIT,
               "restricted_full": restricted >= flag_service.AUTO_LIMIT}, "Flagged customers retrieved.")


@router.delete("/{flag_id}")
def unflag_customer(flag_id: uuid.UUID, request: Request, page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    qa_access.guard_test_target(request, db, page_id=page.id, flag_id=flag_id)
    psid = flag_service.psid_of_flag(db, flag_id, page.id)
    if not flag_service.unflag(db, page.id, flag_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Flag not found.")
    customer_behavior.forget(page.id, psid)   # the owner cleared them: the pointless-message count starts over
    return ok(None, "Flag removed. The bot will reply to this customer again.")


@router.get("/suggestions")
def suggestions(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    """Customers who are sending many pointless messages right now (abusive level),
    not yet flagged — the owner may want to flag them. Also whether today's AI
    budget for this Page is used up."""
    flagged = {r.psid for r in flag_service.list_active(db, page.id)}
    items = [
        {"psid": c["psid"], "customer_id_tail": c["psid"][-6:], "score": c["score"]}
        for c in customer_behavior.abusive_customers(page.id) if c["psid"] not in flagged
    ]
    return ok({"items": items, "count": len(items), "ai_budget_used_up": customer_behavior.cap_reached(page.id)},
              "Suggestions retrieved.")
