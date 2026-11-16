"""Notifications: the super admin's, each manager's and each Page owner's bell and Notifications page.

Any part of the system raises a notice with `raise_notice` and ends it with `resolve`:
  - one line per problem: a notice with a `dedupe_key` that is still open is only bumped (occurrences + 1,
    unread again) instead of adding a second line;
  - a notice is *resolved* when its problem ends (a request decided, a Page reconnected, the AI key working
    again) and is kept as history; history older than RETENTION_DAYS is pruned;
  - every change tells that bell's open panels (notify_bus), so they update live.
Writers never raise: a notification must not break the action that caused it.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy.orm import Session

from app import models
from app.core.http_errors import bad_request
from app.integrations import notify_bus
from app.modules.admin.repositories import notification_repo as repo
from app.modules.admin.repositories.notification_repo import ADMIN, Who

logger = logging.getLogger(__name__)

RETENTION_DAYS = 30
CATEGORIES = ("requests", "meta", "subscription", "ai", "products", "orders", "system")
SEVERITIES = ("critical", "warning", "info")
BELL_SIZE = 5

LABELS = {
    "subscription_assign": "Subscription request",
    "subscription_topup": "Top-up request",
    "page_delete": "Page delete request",
}
ADMIN_REQUESTS_LINK = "/admin/manager-requests"
MANAGER_REQUESTS_LINK = "/manager/requests"


def manager(manager_id: uuid.UUID) -> Who:
    return ("manager", manager_id)


def page_owner(page_id: uuid.UUID) -> Who:
    return ("page", page_id)


def bus_key(who: Who) -> str:
    """The name a live stream listens on: "admin", "manager:<id>" or "page:<id>"."""
    kind, rid = who
    return notify_bus.ADMIN if kind == "admin" else f"{kind}:{rid}"


def _iso(d):
    return d.isoformat() + "Z" if d else None


def serialize(n: models.AdminNotification) -> dict:
    return {"id": str(n.id), "kind": n.kind, "category": n.category, "severity": n.severity, "label": n.label,
            "title": n.title, "body": n.body, "link": n.link,
            "page_id": str(n.page_id) if n.page_id else None, "page_name": n.page_name,
            "details": n.details or {}, "occurrences": n.occurrences or 1,
            "ref_id": str(n.ref_id) if n.ref_id else None,
            "read": n.read_at is not None, "resolved": n.resolved_at is not None,
            "created_at": _iso(n.created_at), "updated_at": _iso(n.updated_at), "resolved_at": _iso(n.resolved_at)}


# ── Writers (used by the rest of the system) ───────────────────────────────────────────────────────

def raise_notice(db: Session, who: Who, *, kind: str, category: str, severity: str, label: str, title: str,
                 link: str, body: Optional[str] = None, page: Optional[models.Page] = None,
                 page_id: Optional[uuid.UUID] = None, page_name: Optional[str] = None,
                 details: Optional[dict] = None, dedupe_key: Optional[str] = None,
                 ref_id: Optional[uuid.UUID] = None, quiet: bool = False) -> None:
    """Add a line to `who`'s bell, or bump the open line with the same dedupe_key. Never raises.

    quiet=True only refreshes an open line's text (e.g. a count that went down) without counting it as a new
    occurrence or making it unread again."""
    try:
        now = datetime.utcnow()
        if page is not None:
            page_id, page_name = page.id, page.page_name or page.page_username
        row = repo.open_by_key(db, who, dedupe_key) if dedupe_key else None
        if row is not None:
            if not quiet:
                row.occurrences = (row.occurrences or 1) + 1
                row.updated_at, row.read_at = now, None          # it happened again: unread again
            row.title, row.body, row.severity, row.link = title, body, severity, link
            if details:
                row.details = {**(row.details or {}), **details}
        elif quiet:
            return                                               # nothing open to refresh
        else:
            kind_, rid = who
            repo.add(db, models.AdminNotification(
                kind=kind, category=category, severity=severity, label=label, title=title, body=body, link=link,
                page_id=page_id, page_name=page_name, details=details or None, dedupe_key=dedupe_key, ref_id=ref_id,
                recipient_id=rid if kind_ == "manager" else None,
                recipient_page_id=rid if kind_ == "page" else None,
                created_at=now, updated_at=now))
        db.commit()
        notify_bus.publish_changed(bus_key(who))
    except Exception as exc:  # noqa: BLE001 — the action that caused it already happened
        db.rollback()
        logger.warning("[NOTIFY] could not write %s: %s", kind, type(exc).__name__)


def resolve(db: Session, who: Who, dedupe_key: str, outcome: Optional[str] = None) -> None:
    """The problem behind `dedupe_key` ended: its open line becomes history. Never raises."""
    try:
        now = datetime.utcnow()
        rows = repo.resolve_key(db, who, dedupe_key, now)
        if not rows:
            return
        if outcome:
            for r in rows:
                r.details = {**(r.details or {}), "Outcome": outcome}
        db.commit()
        notify_bus.publish_changed(bus_key(who))
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("[NOTIFY] could not resolve %s: %s", dedupe_key, type(exc).__name__)


# ── Things about one Page: the super admin and that Page's manager both hear them ─────────────────

def to_page_watchers(db: Session, page: models.Page, **notice) -> None:
    """raise_notice for the super admin and the Page's manager (each with a link into their own panel)."""
    raise_notice(db, ADMIN, link=f"/admin/pages/{page.id}", page=page, **notice)
    if page.manager_id:
        raise_notice(db, manager(page.manager_id), link=f"/manager/pages/{page.id}", page=page, **notice)


def resolve_page_watchers(db: Session, page: models.Page, dedupe_key: str, outcome: str) -> None:
    resolve(db, ADMIN, dedupe_key, outcome)
    if page.manager_id:
        resolve(db, manager(page.manager_id), dedupe_key, outcome)


# ── Manager requests (super admin <-> manager) ─────────────────────────────────────────────────────

def _request_details(kind: str, data: dict) -> dict:
    if kind == "subscription_assign":
        return {"Plan": data.get("bundle_pack_code"), "Amount": f"৳{data.get('amount_paid_bdt')}",
                "Paid by": data.get("payment_method"), "Transaction ID": data.get("payment_ref"), "Note": data.get("note")}
    if kind == "subscription_topup":
        return {"Messages": f"+{data.get('messages')}", "Amount": f"৳{data.get('amount_paid_bdt')}",
                "Paid by": data.get("payment_method"), "Transaction ID": data.get("payment_ref"), "Note": data.get("note")}
    return {"Note": data.get("note")}


def _short(kind: str, data: dict) -> str:
    if kind == "subscription_assign":
        return f"Plan {data.get('bundle_pack_code')} · ৳{data.get('amount_paid_bdt')} via {data.get('payment_method')}"
    if kind == "subscription_topup":
        return f"+{data.get('messages')} messages · ৳{data.get('amount_paid_bdt')} via {data.get('payment_method')}"
    return data.get("note") or ""


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, "", "None")}


def notify_request(db: Session, request: models.ManagerRequest, manager_row: models.Admin, page: models.Page) -> None:
    """A manager sent a request: a line in the super admin's bell until it is decided or cancelled."""
    data = request.data or {}
    who_sent = manager_row.full_name or manager_row.email
    raise_notice(
        db, ADMIN, kind=f"request_{request.kind}", category="requests",
        severity="warning" if request.kind == "page_delete" else "info",
        label=LABELS.get(request.kind, "Request"),
        title=f"{page.page_name or page.page_username} · from {who_sent}", body=_short(request.kind, data) or None,
        link=f"{ADMIN_REQUESTS_LINK}?highlight={request.id}", page=page,
        details=_clean({"Manager": who_sent, **_request_details(request.kind, data)}),
        dedupe_key=f"request:{request.id}", ref_id=request.id)


def request_handled(db: Session, request_id: uuid.UUID, outcome: str) -> None:
    """Approved, rejected or cancelled: the super admin's line becomes history with that outcome."""
    resolve(db, ADMIN, f"request:{request_id}", outcome)


def notify_decision(db: Session, *, manager_id: uuid.UUID, request_id: uuid.UUID, kind: str, page_name: str,
                    data: dict, approved: bool, note: Optional[str] = None, page_id: Optional[uuid.UUID] = None) -> None:
    """The super admin decided: tell the manager who sent the request."""
    what = LABELS.get(kind, "Request")
    if approved:
        body = _short(kind, data) or "Done."
        link = "/manager/pages" if kind == "page_delete" else f"{MANAGER_REQUESTS_LINK}?highlight={request_id}"
    else:
        body = f"Reason: {note}" if note else "No reason was given."
        link = f"{MANAGER_REQUESTS_LINK}?highlight={request_id}"
    raise_notice(
        db, manager(manager_id), kind="decision_approved" if approved else "decision_rejected", category="requests",
        severity="info" if approved else "warning",
        label="Request approved" if approved else "Request rejected",
        title=f"{page_name} · {what}", body=body, link=link, page_id=page_id, page_name=page_name,
        details=_clean({"Request": what, "Decision": "Approved" if approved else "Rejected",
                        "Reason": None if approved else (note or "No reason was given."),
                        **_request_details(kind, data)}))


# ── Reading and managing a bell ────────────────────────────────────────────────────────────────────

def _prune(db: Session) -> None:
    now = datetime.utcnow()
    changed = repo.prune_before(db, now - timedelta(days=RETENTION_DAYS)) + repo.resolve_orphans(db, now)
    if changed:
        db.commit()


def page_list(db: Session, who: Who, *, category=None, severity=None, status="all", unread=False, q=None,
              offset=0, limit=20) -> dict:
    """The Notifications page: filtered, newest first, paged."""
    _prune(db)
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    rows, total = repo.search(db, who, category=category, severity=severity, status=status, unread=unread, q=q,
                              offset=offset, limit=limit)
    _, unread_open = repo.bell(db, who, limit=0)
    return {"items": [serialize(r) for r in rows], "total": total, "offset": offset, "limit": limit,
            "unread": unread_open}


def bell(db: Session, who: Who) -> dict:
    """The small bell: how many are unread and still open, and the newest few."""
    rows, unread = repo.bell(db, who, BELL_SIZE)
    return {"items": [serialize(r) for r in rows], "unread": unread}


def mark_read(db: Session, who: Who, ids: Optional[list[uuid.UUID]]) -> int:
    n = repo.mark_read(db, who, ids, datetime.utcnow())
    db.commit()
    if n:
        notify_bus.publish_changed(bus_key(who))
    return n


def delete_one(db: Session, who: Who, notification_id: uuid.UUID) -> None:
    row = repo.get(db, who, notification_id)           # someone else's notification looks like it does not exist
    if row is None:
        raise bad_request("This notification does not exist.", 404)
    repo.delete(db, row)
    db.commit()
    notify_bus.publish_changed(bus_key(who))


def delete_many(db: Session, who: Who, ids: list[uuid.UUID]) -> int:
    n = repo.delete_ids(db, who, ids)
    db.commit()
    if n:
        notify_bus.publish_changed(bus_key(who))
    return n


def delete_all(db: Session, who: Who) -> int:
    n = repo.delete_all(db, who)
    db.commit()
    if n:
        notify_bus.publish_changed(bus_key(who))
    return n
