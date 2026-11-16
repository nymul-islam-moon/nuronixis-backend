"""Super admin: the Notifications bell — /api/admin/notifications."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.integrations import notify_bus, stream_tickets
from app.modules.admin.services import notification_service as svc, notification_stream

router = APIRouter(prefix="/api/admin/notifications", tags=["admin-notifications"])
_ADMIN = auth.get_current_admin
_TICKET_KIND = "admin-notifications"


@router.get("")
def list_notifications(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    items = svc.list_all(db)
    return ok({"items": items, "count": len(items)}, "Notifications retrieved.")


@router.delete("")
def delete_all_notifications(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok({"deleted": svc.delete_all(db)}, "Notifications cleared.")


@router.delete("/{notification_id}")
def delete_notification(notification_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    svc.delete_one(db, notification_id)
    return ok({"id": str(notification_id)}, "Notification deleted.")


@router.post("/stream-ticket")
async def issue_stream_ticket(admin: models.Admin = Depends(_ADMIN)):
    """A one-time ticket (60 s) for the live stream: EventSource cannot send an Authorization header."""
    ticket = await stream_tickets.issue(_TICKET_KIND, admin.email, "-")
    return ok({"ticket": ticket, "expires_in": stream_tickets.TICKET_TTL_SECONDS}, "Stream ticket issued.")


@router.get("/stream")
async def stream(ticket: str = Query(None)):
    claims = await stream_tickets.consume(ticket or "")
    if not claims or claims.get("kind") != _TICKET_KIND:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired stream ticket")
    return StreamingResponse(notification_stream.events(notify_bus.ADMIN), media_type="text/event-stream",
                             headers=notification_stream.SSE_HEADERS)
