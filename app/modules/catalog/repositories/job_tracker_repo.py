"""Repository for JobTracker — bulk submission / approval / deletion tracking
with SSE-friendly polling shape. All raw db.query() usage lives here so the
service layer can stay focused on state transitions and streaming logic."""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy.orm import Session

from app import models
from app.constants import JobTrackerStatus


def get_by_id(db: Session, job_id: uuid.UUID) -> Optional[models.JobTracker]:
    return (
        db.query(models.JobTracker)
        .filter(models.JobTracker.id == job_id)
        .first()
    )


def get_by_id_for_update(db: Session, job_id: uuid.UUID) -> Optional[models.JobTracker]:
    """Same row, locked until this transaction ends and read fresh from the DB.
    Concurrent progress updates for one job (up to 20 products finishing at the
    same time, each on its own session) queue up on this lock instead of
    overwriting each other's counters."""
    return (
        db.query(models.JobTracker)
        .filter(models.JobTracker.id == job_id)
        .populate_existing()
        .with_for_update()
        .first()
    )


def get_latest_for_page(
    db: Session, page_id: uuid.UUID, job_type: str
) -> Optional[models.JobTracker]:
    return (
        db.query(models.JobTracker)
        .filter(
            models.JobTracker.page_id == page_id,
            models.JobTracker.job_type == job_type,
        )
        .order_by(models.JobTracker.created_at.desc())
        .first()
    )


def list_active(
    db: Session, page_id: Optional[uuid.UUID] = None, limit: int = 10
) -> list[models.JobTracker]:
    """Return pending/processing jobs, optionally scoped to a page."""
    q = db.query(models.JobTracker).filter(
        models.JobTracker.status.in_([JobTrackerStatus.PENDING, JobTrackerStatus.PROCESSING])
    )
    if page_id is not None:
        q = q.filter(models.JobTracker.page_id == page_id)
    return q.order_by(models.JobTracker.created_at.desc()).limit(limit).all()


def delete(db: Session, job: models.JobTracker) -> None:
    db.delete(job)
    db.commit()


def list_stale_active(db: Session, older_than) -> list[models.JobTracker]:
    """Pending/processing jobs with no progress since `older_than`."""
    return (
        db.query(models.JobTracker)
        .filter(
            models.JobTracker.status.in_(["pending", "processing"]),
            models.JobTracker.updated_at < older_than,
        )
        .all()
    )
