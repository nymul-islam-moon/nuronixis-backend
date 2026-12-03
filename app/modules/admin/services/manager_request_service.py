"""What managers ask for, and what the super admin approves.

A manager never changes money or Pages directly. They file a request (assign a plan, top up messages, delete a
Page); the super admin checks the payment outside the app and approves, which runs the same action the admin panel
already has. Rejections carry a short note the manager sees.
"""
from __future__ import annotations

import logging
import uuid

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.core.http_errors import bad_request
from app.modules.admin.repositories import manager_repo
from app.modules.admin.services import notification_service
from app.modules.billing.services import subscription_service, topup_service
from app.modules.pages.services import page_service
from app.schemas_admin import SubscriptionAssignRequest

logger = logging.getLogger(__name__)

KINDS = ("subscription_assign", "subscription_topup", "page_delete")
PAYMENT_METHODS = ("bkash", "nagad", "rocket", "bank", "cash")


def _payment(data: dict, db: Session) -> dict:
    method = str(data.get("payment_method") or "").lower()
    if method not in PAYMENT_METHODS:
        raise bad_request("Choose how the customer paid: " + ", ".join(PAYMENT_METHODS) + ".")
    ref = str(data.get("payment_ref") or "").strip()
    if method != "cash":
        if len(ref) < 6:
            raise bad_request("Enter the payment transaction ID (at least 6 characters).")
        if manager_repo.payment_ref_used(db, ref):
            raise bad_request("This transaction ID is already used by another request.")
    try:
        amount = int(data.get("amount_paid_bdt"))
    except (TypeError, ValueError):
        raise bad_request("Enter the amount the customer paid, in BDT.")
    if amount <= 0:
        raise bad_request("Enter the amount the customer paid, in BDT.")
    return {"payment_method": method, "payment_ref": ref or None, "amount_paid_bdt": amount,
            "note": str(data.get("note") or "").strip()[:200] or None}


def create(db: Session, manager: models.Admin, page_id: uuid.UUID, kind: str, data: dict) -> dict:
    if kind not in KINDS:
        raise bad_request("Unknown request type.")
    page = page_service.get_manager_page_or_404(db, page_id, manager.id)
    if manager_repo.pending_exists(db, page_id, kind):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This Page already has a pending request of this type.")
    if kind == "subscription_assign":
        code = str(data.get("bundle_pack_code") or "").strip()
        # The package decides the products: a Page gets the full allowance and may use all of it or none.
        pack = subscription_service.validate_assignable(db, code, 0)
        n = pack.max_products
        body = {"bundle_pack_code": code, "selected_products": n, **_payment(data, db)}
    elif kind == "subscription_topup":
        try:
            msgs = int(data.get("messages"))
        except (TypeError, ValueError):
            raise bad_request("Enter how many messages to add.")
        if msgs <= 0:
            raise bad_request("Enter how many messages to add.")
        body = {"messages": msgs, **_payment(data, db)}
    else:
        body = {"note": str(data.get("note") or "").strip()[:200] or None}
    row = models.ManagerRequest(manager_id=manager.id, page_id=page_id, kind=kind, data=body, status="pending")
    manager_repo.add(db, row)
    db.commit()
    db.refresh(row)
    notification_service.notify_request(db, row, manager, page)
    return _serialize(row)


def _serialize(r: models.ManagerRequest, page_name: str | None = None, manager_name: str | None = None) -> dict:
    return {
        "id": str(r.id), "page_id": str(r.page_id), "page_name": page_name,
        "manager_id": str(r.manager_id), "manager_name": manager_name,
        "kind": r.kind, "data": r.data or {}, "status": r.status, "note": r.note,
        "created_at": r.created_at.isoformat() + "Z",
        "decided_at": r.decided_at.isoformat() + "Z" if r.decided_at else None,
    }


def list_for_manager(db: Session, manager_id: uuid.UUID, params, status_filter: str | None = None,
                     page_id: uuid.UUID | None = None) -> tuple[list[dict], int]:
    """(one page of this manager's requests, total); optionally one status and/or one Page."""
    rows, total = manager_repo.list_requests_page(db, params, manager_id=manager_id, status=status_filter, page_id=page_id)
    return [_serialize(r, name or username, full or email) for r, name, username, full, email in rows], total


def list_for_admin(db: Session, params, status_filter: str | None = None) -> tuple[list[dict], int, int]:
    """(one page of requests, total matching, pending requests overall)."""
    rows, total = manager_repo.list_requests_page(db, params, status=status_filter)
    items = [_serialize(r, name or username, full or email) for r, name, username, full, email in rows]
    return items, total, manager_repo.pending_request_count(db)


def _pending(db: Session, request_id: uuid.UUID) -> models.ManagerRequest:
    row = manager_repo.get_request(db, request_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found.")
    if row.status != "pending":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This request was already decided.")
    return row


def _page_name(db: Session, page_id: uuid.UUID) -> str:
    page = page_service.get_page(db, page_id)
    return (page.page_name or page.page_username) if page else "A Page"


def approve(db: Session, request_id: uuid.UUID, admin: models.Admin) -> dict:
    """Run the action; the request is marked approved only if it worked (a failure leaves it pending)."""
    from datetime import datetime
    row = _pending(db, request_id)
    d = row.data or {}
    kind, page_id, manager_id = row.kind, row.page_id, row.manager_id
    page_name = _page_name(db, page_id)          # read now: an approved deletion removes the Page
    sold_by = f"Sold by manager {manager_id}" + (f" — {d['note']}" if d.get("note") else "")
    if kind == "subscription_assign":
        subscription_service.assign_to_page(db, page_id, SubscriptionAssignRequest(
            bundle_pack_code=d["bundle_pack_code"], selected_products=d["selected_products"],
            payment_method=d["payment_method"], payment_ref=d.get("payment_ref"),
            payment_note=sold_by, amount_paid_bdt=d["amount_paid_bdt"]), by_admin_id=admin.id)
    elif kind == "subscription_topup":
        topup_service.apply_topup(db, page_id, messages=d["messages"], note=sold_by, by_admin_id=admin.id)
    elif kind == "page_delete":
        logger.warning("[AUDIT] manager %s's delete request %s approved by %s", manager_id, request_id, admin.email)
        page_service.delete_page(db, page_id, admin)       # the request row goes with the Page
        notification_service.request_handled(db, request_id, "Approved — the Page was deleted")
        notification_service.notify_decision(db, manager_id=manager_id, request_id=request_id, kind=kind,
                                             page_name=page_name, data=d, approved=True)
        return {"id": str(request_id), "status": "approved", "kind": kind}
    row = manager_repo.get_request(db, request_id)
    if row is not None:                                   # None: the manager cancelled while the action ran
        row.status, row.decided_by, row.decided_at = "approved", admin.email, datetime.utcnow()
        db.commit()
    else:
        logger.warning("[AUDIT] request %s (%s) was cancelled while it was being approved; the action was applied", request_id, kind)
    notification_service.request_handled(db, request_id, "Approved")
    notification_service.notify_decision(db, manager_id=manager_id, request_id=request_id, kind=kind,
                                         page_name=page_name, data=d, approved=True, page_id=page_id)
    logger.warning("[AUDIT] request %s (%s) approved by %s", request_id, kind, admin.email)
    return _serialize(row) if row is not None else {"id": str(request_id), "status": "approved", "kind": kind}


def reject(db: Session, request_id: uuid.UUID, admin: models.Admin, note: str | None) -> dict:
    from datetime import datetime
    row = _pending(db, request_id)
    row.status, row.decided_by, row.decided_at = "rejected", admin.email, datetime.utcnow()
    row.note = (note or "").strip()[:300] or None
    db.commit()
    notification_service.request_handled(db, request_id, "Rejected" + (f": {row.note}" if row.note else ""))
    notification_service.notify_decision(db, manager_id=row.manager_id, request_id=request_id, kind=row.kind,
                                         page_name=_page_name(db, row.page_id), data=row.data or {},
                                         approved=False, note=row.note, page_id=row.page_id)
    return _serialize(row)


def cancel(db: Session, manager: models.Admin, request_id: uuid.UUID) -> dict:
    """The manager takes a request back: a pending one is cancelled, a rejected one is deleted.

    Both delete the row. An approved request is refused: it is the record of an applied payment, and its
    transaction ID must stay used so it cannot pay for a second plan."""
    row = manager_repo.get_request(db, request_id)
    if row is None or row.manager_id != manager.id:        # another manager's request looks like it does not exist
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found.")
    if row.status == "approved":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="An approved request is kept as a record and cannot be deleted.")
    was_pending = row.status == "pending"
    manager_repo.delete_request(db, row)
    db.commit()
    if was_pending:
        notification_service.request_handled(db, request_id, "Cancelled by the manager")   # it leaves the super admin's bell too
    return {"id": str(request_id), "cancelled": was_pending, "deleted": True}
