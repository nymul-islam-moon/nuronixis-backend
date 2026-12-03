"""Data access for saved Test Lab runs."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models

STALE_AFTER = timedelta(hours=1)    # a "running" run this old lost its process


def add(db: Session, run: models.TesterRun) -> models.TesterRun:
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


def get(db: Session, run_id: uuid.UUID, lock: bool = False) -> models.TesterRun | None:
    q = db.query(models.TesterRun).filter(models.TesterRun.id == run_id)
    return (q.with_for_update() if lock else q).first()


def list_recent(db: Session, page_id: uuid.UUID | None, limit: int) -> list[models.TesterRun]:
    q = db.query(models.TesterRun)
    if page_id is not None:
        q = q.filter(models.TesterRun.page_id == page_id)
    return q.order_by(models.TesterRun.created_at.desc()).limit(limit).all()


def recent_avg_cost_per_message(db: Session, page_id: uuid.UUID, limit: int = 5) -> float | None:
    """Average AI cost of one message over the Page's latest finished runs (for the price estimate)."""
    runs = (db.query(models.TesterRun)
            .filter(models.TesterRun.page_id == page_id, models.TesterRun.summary.isnot(None))
            .order_by(models.TesterRun.created_at.desc()).limit(limit).all())
    values = [r.summary.get("cost", {}).get("avg_per_message_usd") for r in runs if r.summary]
    values = [v for v in values if isinstance(v, (int, float)) and v > 0]
    return sum(values) / len(values) if values else None


def with_log_files(db: Session) -> list[models.TesterRun]:
    return db.query(models.TesterRun).filter(models.TesterRun.log_file.isnot(None)).all()


def stale_running(db: Session, now: datetime | None = None) -> list[models.TesterRun]:
    cutoff = (now or datetime.utcnow()) - STALE_AFTER
    return (db.query(models.TesterRun)
            .filter(models.TesterRun.status == "running", models.TesterRun.created_at < cutoff).all())


def save(db: Session) -> None:
    db.commit()


def next_log_expiry(db: Session):
    """The soonest expiry of a Test Lab log file still on disk (None when there is none)."""
    T = models.TesterRun
    return db.query(func.min(T.log_expires_at)).filter(T.log_file.isnot(None)).scalar()
