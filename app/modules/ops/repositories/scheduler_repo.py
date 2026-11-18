"""scheduled_jobs rows."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app import models

J = models.ScheduledJob


def get(db: Session, key: str) -> Optional[J]:
    return db.query(J).filter(J.key == key).first()


def add(db: Session, row: J) -> None:
    db.add(row)


def due_keys(db: Session, now: datetime) -> list[str]:
    return [r[0] for r in db.query(J.key).filter(J.next_run_at.isnot(None), J.next_run_at <= now).all()]


def claim(db: Session, key: str, now: datetime, stale_before: datetime) -> bool:
    """Mark the job running unless it already runs (a run older than stale_before is taken as dead)."""
    n = (db.query(J).filter(J.key == key, or_(J.running_since.is_(None), J.running_since < stale_before))
         .update({J.running_since: now}, synchronize_session=False))
    db.commit()
    return n == 1
