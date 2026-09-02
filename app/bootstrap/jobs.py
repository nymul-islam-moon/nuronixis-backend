"""Startup cleanup for orphaned jobs.

When Docker goes down mid-run, any job whose status is 'pending' or
'processing' will never finish. On the next boot we mark them 'failed'
so the admin UI doesn't show phantom progress bars and SSE streams don't
hang waiting for events that will never come.
"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.orm import Session

from app import models
from app.constants import JobTrackerStatus

logger = logging.getLogger(__name__)


def kill_orphaned_jobs(db: Session) -> None:
    """Mark every pending/processing job as failed at process start."""
    orphans = (
        db.query(models.JobTracker)
        .filter(models.JobTracker.status.in_([JobTrackerStatus.PENDING, JobTrackerStatus.PROCESSING]))
        .all()
    )
    if not orphans:
        return

    now = datetime.utcnow()
    for job in orphans:
        job.status = JobTrackerStatus.FAILED
        job.error_message = "Server restarted while job was running. Please retry."
        job.completed_at = now
        for item in job.items_progress:
            if item.get("status") in ("pending", "processing"):
                item["status"] = "failed"
                item["message"] = "Interrupted by server restart"

    db.commit()
    logger.warning(
        "[startup] Marked %d orphaned job(s) as failed (server was restarted mid-run)",
        len(orphans),
    )
