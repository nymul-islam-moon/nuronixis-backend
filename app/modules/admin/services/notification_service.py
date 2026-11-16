"""The Notifications bells: the super admin's and each manager's.

Two flows, both live:
  manager sends a request   -> a line in the super admin's bell (removed when the request is handled)
  super admin decides       -> a line in that manager's bell: approved, or rejected with the reason
Every change tells the recipient's open panels (notify_bus). Nothing here may break the action that causes a
notification, so the writers swallow their own failures."""
from __future__ import annotations

import logging
import uuid
from typing import Optional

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
ADMIN_REQUESTS_LINK = "/admin/manager-requests"
MANAGER_REQUESTS_LINK = "/manager/requests"


def _iso(d):
    return d.isoformat() + "Z" if d else None


def _key(recipient_id: Optional[uuid.UUID]) -> str:
    return notify_bus.ADMIN if recipient_id is None else str(recipient_id)


def serialize(n: models.AdminNotification) -> dict:
    return {"id": str(n.id), "kind": n.kind, "label": n.label, "title": n.title, "body": n.body,
            "link": n.link, "ref_id": str(n.ref_id) if n.ref_id else None, "created_at": _iso(n.created_at)}


def _detail(kind: str, data: dict) -> str:
    if kind == "subscription_assign":
        return f"Plan {data.get('bundle_pack_code')} · ৳{data.get('amount_paid_bdt')} via {data.get('payment_method')}"
    if kind == "subscription_topup":
        return f"+{data.get('messages')} messages · ৳{data.get('amount_paid_bdt')} via {data.get('payment_method')}"
    return data.get("note") or ""


def _write(db: Session, row: models.AdminNotification, recipient_id: Optional[uuid.UUID]) -> None:
    repo.add(db, row)
    db.commit()
    notify_bus.publish_changed(_key(recipient_id))


def notify_request(db: Session, request: models.ManagerRequest, manager: models.Admin, page: models.Page) -> None:
    """A manager sent a request: add it to the super admin's bell."""
    try:
        who = manager.full_name or manager.email
        page_name = page.page_name or page.page_username
        _write(db, models.AdminNotification(
            kind=f"request_{request.kind}", label=LABELS.get(request.kind, "Request"),
            title=f"{page_name} · from {who}", body=_detail(request.kind, request.data or {}) or None,
            link=f"{ADMIN_REQUESTS_LINK}?highlight={request.id}", ref_id=request.id, recipient_id=None), None)
    except Exception as exc:  # noqa: BLE001 — the request itself is already saved
        db.rollback()
        logger.warning("[NOTIFY] could not write a notification: %s", type(exc).__name__)


def request_handled(db: Session, request_id: uuid.UUID) -> None:
    """The super admin approved or rejected the request: its line leaves the super admin's bell."""
    try:
        if repo.delete_for_ref(db, request_id):
            db.commit()
            notify_bus.publish_changed(notify_bus.ADMIN)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("[NOTIFY] could not remove a notification: %s", type(exc).__name__)


def notify_decision(db: Session, *, manager_id: uuid.UUID, request_id: uuid.UUID, kind: str, page_name: str,
                    data: dict, approved: bool, note: str | None = None) -> None:
    """The super admin decided: tell the manager who sent the request. Not tied to the request row (a Page that
    was just deleted takes its requests along, and the manager still needs to hear it)."""
    try:
        what = LABELS.get(kind, "Request")
        if approved:
            body = _detail(kind, data) or "Done."
            link = MANAGER_REQUESTS_LINK + f"?highlight={request_id}" if kind != "page_delete" else "/manager/pages"
        else:
            body = f"Reason: {note}" if note else "No reason was given."
            link = f"{MANAGER_REQUESTS_LINK}?highlight={request_id}"
        _write(db, models.AdminNotification(
            kind="decision_approved" if approved else "decision_rejected",
            label="Request approved" if approved else "Request rejected",
            title=f"{page_name} · {what}", body=body, link=link, ref_id=None, recipient_id=manager_id), manager_id)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("[NOTIFY] could not write a decision notice: %s", type(exc).__name__)


def list_all(db: Session, recipient_id: Optional[uuid.UUID] = None) -> list[dict]:
    if recipient_id is None and repo.delete_orphans(db):
        db.commit()
    return [serialize(n) for n in repo.list_newest_first(db, recipient_id)]


def delete_one(db: Session, notification_id: uuid.UUID, recipient_id: Optional[uuid.UUID] = None) -> None:
    row = repo.get(db, notification_id, recipient_id)          # someone else's notification looks like it does not exist
    if row is None:
        raise bad_request("This notification does not exist.", 404)
    repo.delete(db, row)
    db.commit()
    notify_bus.publish_changed(_key(recipient_id))


def delete_all(db: Session, recipient_id: Optional[uuid.UUID] = None) -> int:
    n = repo.delete_all(db, recipient_id)
    db.commit()
    if n:
        notify_bus.publish_changed(_key(recipient_id))
    return n
