"""Super admin: the Notifications bell — /api/admin/notifications."""
from __future__ import annotations

import asyncio
import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.integrations import notify_bus, stream_tickets
from app.modules.admin.services import notification_service as svc

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin/notifications", tags=["admin-notifications"])
_ADMIN = auth.get_current_admin

# Cloudflare (Free) closes a connection that is silent for ~100 s and nginx after 60 s: ping every 25 s.
HEARTBEAT_S = 25.0
# A stream ends after this long; the panel reconnects with a fresh ticket, so a logged-out or revoked
# session cannot keep listening.
MAX_LIFETIME_S = 1800.0
_TICKET_KIND = "admin-notifications"
_SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"}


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


async def _events():
    """SSE: `data: {"type":"changed"}` when the list changed, a comment ping every HEARTBEAT_S otherwise."""
    loop = asyncio.get_running_loop()
    ends_at = loop.time() + MAX_LIFETIME_S
    client = pubsub = None
    try:
        client, pubsub = await notify_bus.subscribe()
    except Exception as exc:  # noqa: BLE001 — without Redis the panel falls back to its 30 s refresh
        logger.warning("[NOTIFY-SSE] pub/sub unavailable: %s", type(exc).__name__)
        return
    try:
        yield "retry: 5000\n\n: connected\n\n"
        while loop.time() < ends_at:
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=min(HEARTBEAT_S, max(0.0, ends_at - loop.time())))
            yield 'data: {"type":"changed"}\n\n' if msg else ": ping\n\n"
    except Exception as exc:  # noqa: BLE001 — Redis dropped: end the stream, the panel reconnects
        logger.warning("[NOTIFY-SSE] stream ended: %s", type(exc).__name__)
    finally:
        await notify_bus.close(client, pubsub)


@router.get("/stream")
async def stream(ticket: str = Query(None)):
    claims = await stream_tickets.consume(ticket or "")
    if not claims or claims.get("kind") != _TICKET_KIND:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired stream ticket")
    return StreamingResponse(_events(), media_type="text/event-stream", headers=_SSE_HEADERS)
