"""Repository for the notification bells (`admin_notifications`): the super admin's, each manager's, each Page owner's.

A bell is addressed by `who`: ("admin", None), ("manager", <admin id>) or ("page", <page id>)."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import List, Optional, Tuple

from sqlalchemy import or_
from sqlalchemy.orm import Query, Session

from app import models

N = models.AdminNotification
Who = Tuple[str, Optional[uuid.UUID]]
ADMIN: Who = ("admin", None)


def _mine(q: Query, who: Who) -> Query:
    kind, rid = who
    if kind == "manager":
        return q.filter(N.recipient_id == rid)
    if kind == "page":
        return q.filter(N.recipient_page_id == rid)
    return q.filter(N.recipient_id.is_(None), N.recipient_page_id.is_(None))


def add(db: Session, row: N) -> None:
    db.add(row)


def open_by_key(db: Session, who: Who, dedupe_key: str) -> Optional[N]:
    return _mine(db.query(N), who).filter(N.dedupe_key == dedupe_key, N.resolved_at.is_(None)).first()


def search(db: Session, who: Who, *, category: Optional[str] = None, severity: Optional[str] = None,
           status: str = "all", unread: bool = False, q: Optional[str] = None,
           offset: int = 0, limit: int = 20) -> tuple[List[N], int]:
    qry = _mine(db.query(N), who)
    if category:
        qry = qry.filter(N.category == category)
    if severity:
        qry = qry.filter(N.severity == severity)
    if status == "open":
        qry = qry.filter(N.resolved_at.is_(None))
    elif status == "resolved":
        qry = qry.filter(N.resolved_at.isnot(None))
    if unread:
        qry = qry.filter(N.read_at.is_(None))
    if q and q.strip():
        like = f"%{q.strip()}%"
        qry = qry.filter(or_(N.title.ilike(like), N.body.ilike(like), N.page_name.ilike(like), N.label.ilike(like)))
    total = qry.count()
    rows = qry.order_by(N.updated_at.desc()).offset(offset).limit(limit).all()
    return rows, total


def bell(db: Session, who: Who, limit: int = 5) -> tuple[List[N], int]:
    """The bell: unread lines that are still open, newest first, and how many there are."""
    qry = _mine(db.query(N), who).filter(N.read_at.is_(None), N.resolved_at.is_(None))
    return qry.order_by(N.updated_at.desc()).limit(limit).all(), qry.count()


def get(db: Session, who: Who, notification_id: uuid.UUID) -> Optional[N]:
    return _mine(db.query(N), who).filter(N.id == notification_id).first()


def mark_read(db: Session, who: Who, ids: Optional[list[uuid.UUID]], now: datetime) -> int:
    """ids None = all of this bell."""
    qry = _mine(db.query(N), who).filter(N.read_at.is_(None))
    if ids is not None:
        if not ids:
            return 0
        qry = qry.filter(N.id.in_(ids))
    return qry.update({N.read_at: now}, synchronize_session=False)


def resolve_key(db: Session, who: Who, dedupe_key: str, now: datetime) -> List[N]:
    rows = _mine(db.query(N), who).filter(N.dedupe_key == dedupe_key, N.resolved_at.is_(None)).all()
    for r in rows:
        r.resolved_at, r.updated_at = now, now
    return rows


def delete(db: Session, row: N) -> None:
    db.delete(row)


def delete_ids(db: Session, who: Who, ids: list[uuid.UUID]) -> int:
    if not ids:
        return 0
    return _mine(db.query(N), who).filter(N.id.in_(ids)).delete(synchronize_session=False)


def delete_all(db: Session, who: Who) -> int:
    return _mine(db.query(N), who).delete(synchronize_session=False)


def resolve_orphans(db: Session, now: datetime) -> int:
    """Super admin lines about a request that no longer exists (its Page was deleted): resolve them."""
    alive = db.query(models.ManagerRequest.id)
    return (db.query(N).filter(N.recipient_id.is_(None), N.recipient_page_id.is_(None), N.ref_id.isnot(None),
                               N.resolved_at.is_(None), ~N.ref_id.in_(alive))
            .update({N.resolved_at: now, N.updated_at: now}, synchronize_session=False))


def prune_before(db: Session, cutoff: datetime) -> int:
    """History older than the retention window goes."""
    return db.query(N).filter(N.updated_at < cutoff).delete(synchronize_session=False)
