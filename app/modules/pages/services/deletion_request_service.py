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

APPROVAL_DAYS = 7
R = models.AccountDeletionRequest


def get_for_page(db: Session, page_id: uuid.UUID) -> Optional[R]:
    row = db.query(R).filter(R.page_id == page_id).first()
    if row and row.status == "approved" and row.expires_at and row.expires_at <= datetime.utcnow():
        db.delete(row)               # an approval nobody used lapses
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


def request(db: Session, page_id: uuid.UUID) -> R:
    row = get_for_page(db, page_id)
    if row is not None and row.status in ("pending", "approved"):
        return row
    if row is None:
        row = R(page_id=page_id)
        db.add(row)
    row.status, row.requested_at = "pending", datetime.utcnow()
    row.decided_at = row.decided_by = row.expires_at = row.note = None
    db.commit()
    db.refresh(row)
    return row


def cancel(db: Session, page_id: uuid.UUID) -> None:
    row = get_for_page(db, page_id)
    if row is not None:
        db.delete(row)
        db.commit()


def is_approved(db: Session, page_id: uuid.UUID) -> bool:
    row = get_for_page(db, page_id)
    return row is not None and row.status == "approved"


def list_for_admin(db: Session) -> list[dict]:
    rows = (db.query(R, models.Page.page_name, models.Page.page_username)
            .join(models.Page, models.Page.id == R.page_id)
            .order_by(R.requested_at.desc()).all())
    return [{"id": str(r.id), "page_id": str(r.page_id), "page_name": name or username, **payload(r)}
            for r, name, username in rows]


def _pending(db: Session, request_id: uuid.UUID) -> R:
    row = db.query(R).filter(R.id == request_id).first()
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
    return row


def reject(db: Session, request_id: uuid.UUID, admin_email: str | None, note: str | None) -> R:
    row = _pending(db, request_id)
    row.status, row.decided_at, row.decided_by = "rejected", datetime.utcnow(), admin_email
    row.note = (note or "").strip()[:300] or None
    db.commit()
    return row
