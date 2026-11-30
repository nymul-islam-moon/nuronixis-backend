"""scheduled_jobs rows."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from app import models

J = models.ScheduledJob


def get(db: Session, key: str) -> Optional[J]:
    return db.query(J).filter(J.key == key).first()


def add(db: Session, row: J) -> None:
    db.add(row)


def due_keys(db: Session, now: datetime) -> list[str]:
    return [r[0] for r in db.query(J.key).filter(J.next_run_at.isnot(None), J.next_run_at <= now).all()]
