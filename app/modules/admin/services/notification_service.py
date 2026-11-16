"""The super admin's Notifications bell: what is written, shown and removed.

Today one source exists: a manager's request (assign a plan, top up, delete a Page). It is written when the manager
sends it and removed when the super admin approves or rejects it. Every change tells the open panels (notify_bus).
Nothing here may break the action that causes a notification, so writers go through `safely`."""
from __future__ import annotations

import logging
import uuid

from sqlalchemy.orm import Session

from app import models
from app.core.http_errors import bad_request
from app.integrations import notify_bus
from app.modules.admin.repositories import notification_repo as repo

logger = logging.getLogger(__name__)

LABELS = {
    "subscription_assign": "Subscription request",
    "subscription_topup": "Top-up request",
    "page_delete": "Page delete request",
}
REQUESTS_LINK = "/admin/manager-requests"


def _iso(d):
    return d.isoformat() + "Z" if d else None


def serialize(n: models.AdminNotification) -> dict:
    return {"id": str(n.id), "kind": n.kind, "label": n.label, "title": n.title, "body": n.body,
            "link": n.link, "ref_id": str(n.ref_id) if n.ref_id else None, "created_at": _iso(n.created_at)}


def _detail(kind: str, data: dict) -> str:
    if kind == "subscription_assign":
        return f"Plan {data.get('bundle_pack_code')} · ৳{data.get('amount_paid_bdt')} via {data.get('payment_method')}"
    if kind == "subscription_topup":
        return f"+{data.get('messages')} messages · ৳{data.get('amount_paid_bdt')} via {data.get('payment_method')}"
    return data.get("note") or ""


def notify_request(db: Session, request: models.ManagerRequest, manager: models.Admin, page: models.Page) -> None:
    """A manager sent a request: add it to the bell."""
    try:
        who = manager.full_name or manager.email
        page_name = page.page_name or page.page_username
        repo.add(db, models.AdminNotification(
            kind=f"request_{request.kind}", label=LABELS.get(request.kind, "Request"),
            title=f"{page_name} · from {who}", body=_detail(request.kind, request.data or {}) or None,
            link=f"{REQUESTS_LINK}?highlight={request.id}", ref_id=request.id))
        db.commit()
        notify_bus.publish_changed()
    except Exception as exc:  # noqa: BLE001 — the request itself is already saved
        db.rollback()
        logger.warning("[NOTIFY] could not write a notification: %s", type(exc).__name__)


def request_handled(db: Session, request_id: uuid.UUID) -> None:
    """The super admin approved or rejected the request: its notification goes away."""
    try:
        if repo.delete_for_ref(db, request_id):
            db.commit()
            notify_bus.publish_changed()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("[NOTIFY] could not remove a notification: %s", type(exc).__name__)


def list_all(db: Session) -> list[dict]:
    if repo.delete_orphans(db):
        db.commit()
    return [serialize(n) for n in repo.list_newest_first(db)]


def delete_one(db: Session, notification_id: uuid.UUID) -> None:
    row = repo.get(db, notification_id)
    if row is None:
        raise bad_request("This notification does not exist.", 404)
    repo.delete(db, row)
    db.commit()
    notify_bus.publish_changed()


def delete_all(db: Session) -> int:
    n = repo.delete_all(db)
    db.commit()
    if n:
        notify_bus.publish_changed()
    return n
