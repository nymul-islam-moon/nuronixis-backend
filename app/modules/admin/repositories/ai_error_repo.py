"""Repository for the grouped AI API errors (`ai_api_errors`)."""
from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models

E = models.AiApiError


def get_by_fingerprint(db: Session, fingerprint: str) -> Optional[E]:
    return db.query(E).filter(E.fingerprint == fingerprint).first()


def add(db: Session, row: E) -> None:
    db.add(row)


def list_recent(db: Session, limit: int) -> List[E]:
    return db.query(E).order_by(E.last_seen.desc()).limit(limit).all()


def count_since(db: Session, since: datetime) -> int:
    """How many failed calls were recorded since `since` (sum of the counts of rows seen since then)."""
    return int(db.query(func.coalesce(func.sum(E.count), 0)).filter(E.last_seen >= since).scalar() or 0)


def clear(db: Session) -> int:
    return db.query(E).delete(synchronize_session=False)


def prune_before(db: Session, cutoff: datetime) -> int:
    return db.query(E).filter(E.last_seen < cutoff).delete(synchronize_session=False)
