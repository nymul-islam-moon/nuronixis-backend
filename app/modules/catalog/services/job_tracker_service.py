"""Service for managing job tracking (bulk submission/approval with SSE support)."""
import uuid
import logging
from datetime import datetime
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified
from app import models
from app.modules.catalog.repositories import job_tracker_repo
from app.constants import JobTrackerStatus
from app.integrations import job_progress_bus

logger = logging.getLogger(__name__)


def create_job(db: Session, job_type: str, page_id: uuid.UUID, upload_ids: list, admin_id: uuid.UUID = None) -> models.JobTracker:
    """Create a new job tracker for bulk operations."""
    items_progress = [
        {
            "upload_id": str(uid),
            "status": "pending",
            "message": "Waiting to process"
        }
        for uid in upload_ids
    ]

    job = models.JobTracker(
        job_type=job_type,
        page_id=page_id,
        admin_id=admin_id,
        status=JobTrackerStatus.PENDING,
        total_items=len(upload_ids),
        items_progress=items_progress
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def get_job(db: Session, job_id: uuid.UUID) -> models.JobTracker:
    """Get job by ID."""
    return job_tracker_repo.get_by_id(db, job_id)


def update_item_status(db: Session, job_id: uuid.UUID, upload_id: str, status: str, message: str = ""):
    """Update status of a single item in the job."""
    print(f"[UPDATE_ITEM_STATUS] Updating {upload_id} to {status}", flush=True)
    logger.info(f"[UPDATE_ITEM_STATUS] Updating {upload_id} to {status}")

    job = job_tracker_repo.get_by_id(db, job_id)
    if not job:
        print(f"[UPDATE_ITEM_STATUS] Job {job_id} not found", flush=True)
        logger.warning(f"[UPDATE_ITEM_STATUS] Job {job_id} not found")
        return

    print(f"[UPDATE_ITEM_STATUS] Found job, updating items_progress", flush=True)
    for item in job.items_progress:
        if item["upload_id"] == upload_id:
            item["status"] = status
            if message:
                item["message"] = message
            print(f"[UPDATE_ITEM_STATUS] Updated item: {item}", flush=True)
            break

    if status == "completed":
        job.processed_items += 1
        print(f"[UPDATE_ITEM_STATUS] Incremented processed_items to {job.processed_items}", flush=True)
    elif status == "failed":
        job.failed_items += 1
        print(f"[UPDATE_ITEM_STATUS] Incremented failed_items to {job.failed_items}", flush=True)

    flag_modified(job, "items_progress")
    print(f"[UPDATE_ITEM_STATUS] Committing to DB", flush=True)
    db.commit()
    print(f"[UPDATE_ITEM_STATUS] Refreshing job", flush=True)
    db.refresh(job)
    job_progress_bus.publish_changed(job_id)
    print(f"[UPDATE_ITEM_STATUS] Done. Job state: processed={job.processed_items}, failed={job.failed_items}", flush=True)


def mark_job_processing(db: Session, job_id: uuid.UUID):
    """Mark job as currently processing."""
    job = get_job(db, job_id)
    if job:
        job.status = JobTrackerStatus.PROCESSING
        db.commit()
        db.refresh(job)
        job_progress_bus.publish_changed(job_id)


def mark_job_completed(db: Session, job_id: uuid.UUID):
    """Mark job as completed."""
    job = get_job(db, job_id)
    if job:
        job.status = JobTrackerStatus.COMPLETED
        job.completed_at = datetime.utcnow()
        db.commit()
        db.refresh(job)
        job_progress_bus.publish_changed(job_id)


def mark_job_failed(db: Session, job_id: uuid.UUID, error_message: str):
    """Mark job as failed with error message."""
    job = get_job(db, job_id)
    if job:
        job.status = JobTrackerStatus.FAILED
        job.error_message = error_message
        job.completed_at = datetime.utcnow()
        db.commit()
        db.refresh(job)
        job_progress_bus.publish_changed(job_id)


def get_latest_job_for_page(db: Session, page_id: uuid.UUID, job_type: str) -> models.JobTracker:
    """Get the most recent job for a page."""
    return job_tracker_repo.get_latest_for_page(db, page_id, job_type)


def list_active_jobs(db: Session, page_id: uuid.UUID | None = None, limit: int = 10) -> list[models.JobTracker]:
    """List pending/processing jobs, optionally scoped to a page."""
    return job_tracker_repo.list_active(db, page_id=page_id, limit=limit)


def delete_job(db: Session, job: models.JobTracker) -> None:
    """Hard-delete a job record (only used for cleanup after dismiss)."""
    job_tracker_repo.delete(db, job)
