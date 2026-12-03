"""scheduled_jobs rows."""
from __future__ import annotations

from typing import Optional

from sqlalchemy.orm import Session

from app import models

J = models.ScheduledJob


def get(db: Session, key: str) -> Optional[J]:
    return db.query(J).filter(J.key == key).first()


def add(db: Session, row: J) -> None:
    db.add(row)
