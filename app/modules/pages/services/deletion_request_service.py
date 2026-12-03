"""Page deletion: the owner asks, and the page and all of its data are removed 24 hours later.

The owner confirms with the password and the Page's name. The deletion is due exactly 24 hours after the request
and the owner can cancel until then. The Maintenance job (maintenance_service) removes every page whose time has
come, using page_service.delete_page, which removes everything stored for the Page.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.integrations import scheduler_state
from app.modules.pages.repositories import deletion_request_repo as repo

logger = logging.getLogger(__name__)
DELETE_AFTER = timedelta(hours=24)
SCHEDULED = "scheduled"
R = models.AccountDeletionRequest


def get_for_page(db: Session, page_id: uuid.UUID) -> Optional[R]:
    row = repo.get_by_page(db, page_id)
    return row if row is not None and row.status == SCHEDULED else None


def payload(row: Optional[R]) -> dict:
    if row is None:
        return {"status": "none"}
    return {
        "status": row.status,
        "requested_at": row.requested_at.isoformat() + "Z",
        "delete_at": row.expires_at.isoformat() + "Z" if row.expires_at else None,
    }


def schedule(db: Session, page: models.Page, password: str, confirm_name: str) -> R:
    """Check the owner's password and the Page's name, then schedule the removal for 24 hours from now."""
    if not auth.verify_password(password or "", page.page_password_hash or ""):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="The password is not correct.")
    expected = (page.page_name or page.page_username or "").strip().lower()
    if not expected or (confirm_name or "").strip().lower() != expected:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Type the Page name exactly as shown to confirm.")
    row = repo.get_by_page(db, page.id)
    if row is None:
        row = R(page_id=page.id)
        repo.add(db, row)
    now = datetime.utcnow()
    row.status, row.requested_at, row.expires_at = SCHEDULED, now, now + DELETE_AFTER
    row.decided_at = row.decided_by = row.note = None
    db.commit()
    db.refresh(row)
    scheduler_state.mark_due_at(scheduler_state.PAGE_DELETIONS, row.expires_at)
    return row


def cancel(db: Session, page_id: uuid.UUID) -> None:
    row = get_for_page(db, page_id)
    if row is not None:
        repo.delete(db, row)
        db.commit()


def run_due(db: Session) -> int:
    """Remove every page whose scheduled time has come. Returns how many were removed."""
    from app.modules.pages.services import page_service  # noqa: PLC0415 — page_service imports this module

    due = repo.list_due(db, datetime.utcnow())
    removed = 0
    for row in due:
        page_id = row.page_id
        try:
            page_service.delete_page(db, page_id)   # its request row goes with the page; commits on its own
            removed += 1
        except Exception:  # noqa: BLE001 — one Page that fails must not block the others; it is retried next run
            db.rollback()
            logger.exception("[PAGE-DELETE] page %s could not be deleted; retried on the next run", page_id)
    return removed


def list_for_admin(db: Session, params) -> tuple[list[dict], int, int]:
    """(one page of the scheduled deletions, total matching, scheduled overall)."""
    rows, total = repo.list_scheduled_page(db, params)
    items = [{"id": str(r.id), "page_id": str(r.page_id), "page_name": name or username, **payload(r)}
             for r, name, username in rows]
    return items, total, repo.scheduled_count(db)


def next_due(db: Session) -> Optional[datetime]:
    """When the next scheduled Page deletion is due (None when there is none)."""
    return repo.next_expiry(db)
