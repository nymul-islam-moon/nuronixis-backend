"""Account deletion needs the admin's approval.

The owner requests; the admin approves (valid APPROVAL_DAYS) or rejects with a note; only then
page_service.delete_own_account runs. This keeps a real owner, or anyone with a login, from deleting a
whole Page by mistake in one step. The Privacy Policy and the Data Deletion page describe this flow.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.modules.admin.services import notification_service
from app.modules.pages.repositories import deletion_request_repo as repo

APPROVAL_DAYS = 7
R = models.AccountDeletionRequest


def get_for_page(db: Session, page_id: uuid.UUID) -> Optional[R]:
    row = repo.get_by_page(db, page_id)
    if row and row.status == "approved" and row.expires_at and row.expires_at <= datetime.utcnow():
        repo.delete(db, row)         # an approval nobody used lapses
        db.commit()
        return None
    return row


def payload(row: Optional[R]) -> dict:
    if row is None:
        return {"status": "none"}
    return {
        "status": row.status,
        "requested_at": row.requested_at.isoformat() + "Z",
        "decided_at": row.decided_at.isoformat() + "Z" if row.decided_at else None,
        "expires_at": row.expires_at.isoformat() + "Z" if row.expires_at else None,
        "note": row.note,
    }


# ── The super admin's notice: one line per Page while its deletion request waits ─────────────────

def _key(page_id) -> str:
    return f"deletion:{page_id}"


def _notify_new(db: Session, page_id: uuid.UUID) -> None:
    from app.modules.pages.services import page_service   # noqa: PLC0415 — page_service imports this module
    page = page_service.get_page(db, page_id)
    if page is None:
        return
    name = page.page_name or page.page_username
    notification_service.raise_notice(
        db, notification_service.ADMIN, kind="account_deletion_request", category="requests", severity="warning",
        label="Account deletion request", title=f"{name} · wants to delete the account",
        body="The Page owner asked to delete their account and all its data. Approve or reject it.",
        link="/console/deletion-requests", page=page, dedupe_key=_key(page_id))


def request(db: Session, page_id: uuid.UUID) -> R:
    row = get_for_page(db, page_id)
    if row is not None and row.status in ("pending", "approved"):
        return row
    if row is None:
        row = R(page_id=page_id)
        repo.add(db, row)
    row.status, row.requested_at = "pending", datetime.utcnow()
    row.decided_at = row.decided_by = row.expires_at = row.note = None
    db.commit()
    db.refresh(row)
    _notify_new(db, page_id)
    return row


def cancel(db: Session, page_id: uuid.UUID) -> None:
    row = get_for_page(db, page_id)
    if row is not None:
        was_pending = row.status == "pending"
        repo.delete(db, row)
        db.commit()
        if was_pending:
            notification_service.resolve(db, notification_service.ADMIN, _key(page_id), "Cancelled by the owner")


def is_approved(db: Session, page_id: uuid.UUID) -> bool:
    row = get_for_page(db, page_id)
    return row is not None and row.status == "approved"


def list_for_admin(db: Session, params, status: str | None = None) -> tuple[list[dict], int, int]:
    """(one page of deletion requests, total matching, pending overall)."""
    rows, total = repo.list_with_pages_page(db, params, status)
    items = [{"id": str(r.id), "page_id": str(r.page_id), "page_name": name or username, **payload(r)}
             for r, name, username in rows]
    return items, total, repo.pending_count(db)


def _pending(db: Session, request_id: uuid.UUID) -> R:
    row = repo.get_by_id(db, request_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found.")
    if row.status != "pending":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This request was already decided.")
    return row


def approve(db: Session, request_id: uuid.UUID, admin_email: str | None) -> R:
    row = _pending(db, request_id)
    now = datetime.utcnow()
    row.status, row.decided_at, row.decided_by = "approved", now, admin_email
    row.expires_at = now + timedelta(days=APPROVAL_DAYS)
    db.commit()
    notification_service.resolve(db, notification_service.ADMIN, _key(row.page_id), "Approved")
    notification_service.raise_notice(
        db, notification_service.page_owner(row.page_id), kind="account_deletion_approved", category="requests",
        severity="warning", label="Deletion approved", title="Your account deletion was approved",
        body=f"You can now delete your account from Privacy & data. The approval is valid for {APPROVAL_DAYS} days.",
        link="/shop/privacy", page_id=row.page_id,
        details={"Valid until": row.expires_at.strftime("%d %b %Y") if row.expires_at else None})
    return row


def reject(db: Session, request_id: uuid.UUID, admin_email: str | None, note: str | None) -> R:
    row = _pending(db, request_id)
    row.status, row.decided_at, row.decided_by = "rejected", datetime.utcnow(), admin_email
    row.note = (note or "").strip()[:300] or None
    db.commit()
    notification_service.resolve(db, notification_service.ADMIN, _key(row.page_id),
                                 "Rejected" + (f": {row.note}" if row.note else ""))
    notification_service.raise_notice(
        db, notification_service.page_owner(row.page_id), kind="account_deletion_rejected", category="requests",
        severity="info", label="Deletion rejected", title="Your account deletion request was rejected",
        body=f"Reason: {row.note}" if row.note else "No reason was given.",
        link="/shop/privacy", page_id=row.page_id, details={"Reason": row.note})
    return row
