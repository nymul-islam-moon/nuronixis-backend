"""Manager: the Notifications bell — /api/manager/notifications (a manager sees only their own)."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.integrations import stream_tickets
from app.modules.admin.services import notification_service as svc, notification_stream

router = APIRouter(prefix="/api/manager/notifications", tags=["manager-notifications"])
_M = auth.get_current_manager
_TICKET_KIND = "manager-notifications"


@router.get("")
def list_notifications(manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    items = svc.list_all(db, manager.id)
    return ok({"items": items, "count": len(items)}, "Notifications retrieved.")


@router.delete("")
def delete_all_notifications(manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    return ok({"deleted": svc.delete_all(db, manager.id)}, "Notifications cleared.")


@router.delete("/{notification_id}")
def delete_notification(notification_id: uuid.UUID, manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    svc.delete_one(db, notification_id, manager.id)
    return ok({"id": str(notification_id)}, "Notification deleted.")


@router.post("/stream-ticket")
async def issue_stream_ticket(manager: models.Admin = Depends(_M)):
    ticket = await stream_tickets.issue(_TICKET_KIND, str(manager.id), "-")
    return ok({"ticket": ticket, "expires_in": stream_tickets.TICKET_TTL_SECONDS}, "Stream ticket issued.")


@router.get("/stream")
async def stream(ticket: str = Query(None)):
    claims = await stream_tickets.consume(ticket or "")
    if not claims or claims.get("kind") != _TICKET_KIND:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired stream ticket")
    return StreamingResponse(notification_stream.events(claims["subject"]), media_type="text/event-stream",
                             headers=notification_stream.SSE_HEADERS)
