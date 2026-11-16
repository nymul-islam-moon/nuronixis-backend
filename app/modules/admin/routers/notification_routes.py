"""The Notifications endpoints, built once and mounted for each kind of account.

    GET    {prefix}                 the Notifications page: filters + paging
    GET    {prefix}/summary         the bell: unread count + the newest few
    POST   {prefix}/read             mark read: {"ids": [...]} or {"all": true}
    POST   {prefix}/delete           delete selected: {"ids": [...]}
    DELETE {prefix}                  clear all
    DELETE {prefix}/{id}             delete one
    POST   {prefix}/stream-ticket    one-time ticket for the live stream (EventSource cannot send a header)
    GET    {prefix}/stream?ticket=   the live stream (SSE)
Every route only ever sees the caller's own bell.
"""
from __future__ import annotations

import uuid
from typing import Callable, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.api_response import ok
from app.core.database import get_db
from app.integrations import stream_tickets
from app.modules.admin.services import notification_service as svc, notification_stream

Category = Literal["requests", "meta", "subscription", "ai", "products", "orders", "system"]
Severity = Literal["critical", "warning", "info"]
Status = Literal["all", "open", "resolved"]


class IdsBody(BaseModel):
    ids: List[uuid.UUID] = Field(default_factory=list, max_length=500)
    all: bool = False


def make_router(*, prefix: str, tag: str, account: Callable, who_of: Callable, ticket_kind: str) -> APIRouter:
    """`account` is the auth dependency; `who_of(account)` gives the bell (see notification_repo.Who)."""
    router = APIRouter(prefix=prefix, tags=[tag])

    @router.get("")
    def list_notifications(category: Optional[Category] = None, severity: Optional[Severity] = None,
                           status_: Status = Query("all", alias="status"), unread: bool = False,
                           q: Optional[str] = Query(None, max_length=100), offset: int = Query(0, ge=0),
                           limit: int = Query(20, ge=1, le=100),
                           me=Depends(account), db: Session = Depends(get_db)):
        return ok(svc.page_list(db, who_of(me), category=category, severity=severity, status=status_,
                                unread=unread, q=q, offset=offset, limit=limit), "Notifications retrieved.")

    @router.get("/summary")
    def summary(me=Depends(account), db: Session = Depends(get_db)):
        return ok(svc.bell(db, who_of(me)), "Notifications retrieved.")

    @router.post("/read")
    def mark_read(body: IdsBody, me=Depends(account), db: Session = Depends(get_db)):
        n = svc.mark_read(db, who_of(me), None if body.all else body.ids)
        return ok({"updated": n}, "Marked as read.")

    @router.post("/delete")
    def delete_selected(body: IdsBody, me=Depends(account), db: Session = Depends(get_db)):
        return ok({"deleted": svc.delete_many(db, who_of(me), body.ids)}, "Notifications deleted.")

    @router.delete("")
    def delete_all(me=Depends(account), db: Session = Depends(get_db)):
        return ok({"deleted": svc.delete_all(db, who_of(me))}, "Notifications cleared.")

    @router.delete("/{notification_id}")
    def delete_one(notification_id: uuid.UUID, me=Depends(account), db: Session = Depends(get_db)):
        svc.delete_one(db, who_of(me), notification_id)
        return ok({"id": str(notification_id)}, "Notification deleted.")

    @router.post("/stream-ticket")
    async def issue_stream_ticket(me=Depends(account)):
        ticket = await stream_tickets.issue(ticket_kind, svc.bus_key(who_of(me)), "-")
        return ok({"ticket": ticket, "expires_in": stream_tickets.TICKET_TTL_SECONDS}, "Stream ticket issued.")

    @router.get("/stream")
    async def stream(ticket: str = Query(None)):
        claims = await stream_tickets.consume(ticket or "")
        if not claims or claims.get("kind") != ticket_kind:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired stream ticket")
        return StreamingResponse(notification_stream.events(claims["subject"]), media_type="text/event-stream",
                                 headers=notification_stream.SSE_HEADERS)

    return router
