"""Repository for the super admin's notifications (`admin_notifications`)."""
from __future__ import annotations

import uuid
from typing import List, Optional

from sqlalchemy.orm import Session

from app import models

N = models.AdminNotification


def add(db: Session, row: N) -> None:
    db.add(row)


def list_newest_first(db: Session, limit: int = 100) -> List[N]:
    return db.query(N).order_by(N.created_at.desc()).limit(limit).all()


def get(db: Session, notification_id: uuid.UUID) -> Optional[N]:
    return db.query(N).filter(N.id == notification_id).first()


def delete(db: Session, row: N) -> None:
    db.delete(row)


def delete_for_ref(db: Session, ref_id: uuid.UUID) -> int:
    return db.query(N).filter(N.ref_id == ref_id).delete(synchronize_session=False)


def delete_all(db: Session) -> int:
    return db.query(N).delete(synchronize_session=False)


def delete_orphans(db: Session) -> int:
    """Notifications whose request no longer exists (a Page was deleted, which removes its requests)."""
    alive = db.query(models.ManagerRequest.id)
    return db.query(N).filter(N.ref_id.isnot(None), ~N.ref_id.in_(alive)).delete(synchronize_session=False)
