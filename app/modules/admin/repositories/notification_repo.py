"""Repository for the notification bells (`admin_notifications`): the super admin's and each manager's."""
from __future__ import annotations

import uuid
from typing import List, Optional

from sqlalchemy.orm import Session

from app import models

N = models.AdminNotification


def _mine(q, recipient_id: Optional[uuid.UUID]):
    """recipient_id None = the super admin's bell."""
    return q.filter(N.recipient_id.is_(None)) if recipient_id is None else q.filter(N.recipient_id == recipient_id)


def add(db: Session, row: N) -> None:
    db.add(row)


def list_newest_first(db: Session, recipient_id: Optional[uuid.UUID], limit: int = 100) -> List[N]:
    return _mine(db.query(N), recipient_id).order_by(N.created_at.desc()).limit(limit).all()


def get(db: Session, notification_id: uuid.UUID, recipient_id: Optional[uuid.UUID]) -> Optional[N]:
    return _mine(db.query(N), recipient_id).filter(N.id == notification_id).first()


def delete(db: Session, row: N) -> None:
    db.delete(row)


def delete_for_ref(db: Session, ref_id: uuid.UUID) -> int:
    """The super admin's notification about this request (a manager's result notice is not touched)."""
    return db.query(N).filter(N.ref_id == ref_id, N.recipient_id.is_(None)).delete(synchronize_session=False)


def delete_all(db: Session, recipient_id: Optional[uuid.UUID]) -> int:
    return _mine(db.query(N), recipient_id).delete(synchronize_session=False)


def delete_orphans(db: Session) -> int:
    """Super admin notifications whose request no longer exists (a Page was deleted, which removes its requests)."""
    alive = db.query(models.ManagerRequest.id)
    return (db.query(N).filter(N.recipient_id.is_(None), N.ref_id.isnot(None), ~N.ref_id.in_(alive))
            .delete(synchronize_session=False))
