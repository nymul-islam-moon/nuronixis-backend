"""Page panel: customers waiting for an expert — /api/page/handoffs.

The bot handed the conversation over (see customers/services/waiting_service). The owner sees who waits and
why, replies in the Facebook inbox, and presses Done to let the bot answer that customer again.
"""
from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.modules.customers.services import waiting_service

router = APIRouter(prefix="/api/page/handoffs", tags=["page-handoffs"])


def _serialize(row: models.FlaggedCustomer) -> dict:
    now = datetime.utcnow()
    return {
        "id": str(row.id),
        "psid": row.psid,                       # the same id the Messages list uses, so Reply opens this chat
        "customer_id_tail": row.psid[-6:],
        "reason": row.note,
        "last_message": row.last_message,
        "waiting_since": row.flagged_at.isoformat() + "Z",
        "waiting_minutes": max(0, int((now - row.flagged_at).total_seconds() // 60)),
        "last_message_at": row.last_message_at.isoformat() + "Z" if row.last_message_at else None,
        "minutes_left": max(0, int((row.ends_at - now).total_seconds() // 60)),
    }


@router.get("")
def list_handoffs(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    rows = waiting_service.list_waiting(db, page.id)
    return ok({"items": [_serialize(r) for r in rows], "count": len(rows)}, "Waiting customers retrieved.")


@router.delete("/{handoff_id}")
def done(handoff_id: uuid.UUID, page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    if not waiting_service.finish(db, page.id, handoff_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This customer is not waiting any more.")
    return ok(None, "Done. The bot will answer this customer again.")
