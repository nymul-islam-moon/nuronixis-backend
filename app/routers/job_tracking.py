"""Job status polling endpoint for tracking bulk submissions/approvals."""
import uuid
import logging
from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.orm import Session
from app.database import get_db
from app.auth import get_current_page, get_current_admin, verify_token
from app import models
from app.services import job_tracker_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["job-tracking"])


def get_job_status(job_id: uuid.UUID, db: Session):
    """Get current job status for polling - always fresh from DB."""
    # Expire all cached objects to force fresh query
    db.expire_all()

    job = job_tracker_service.get_job(db, job_id)
    if not job:
        logger.warning(f"[JOB STATUS] Job {job_id} not found")
        return None

    return {
        "job_id": str(job.id),
        "status": job.status,
        "total_items": job.total_items,
        "processed_items": job.processed_items,
        "failed_items": job.failed_items,
        "progress_percent": round((job.processed_items + job.failed_items) / job.total_items * 100) if job.total_items > 0 else 0,
        "items_progress": job.items_progress,
        "error_message": job.error_message
    }


@router.get("/page/jobs/{job_id}")
def get_page_job_status(job_id: uuid.UUID, token: str = Query(None),
                       db: Session = Depends(get_db)):
    """Get status of page owner's job.

    Accepts auth via query param (token) for client compatibility.
    Frontend should poll this every 2 seconds.
    """
    logger.info(f"[PAGE JOB STATUS] Poll request for job {job_id}")

    if token:
        payload = verify_token(token)
        if not payload or payload.get("type") != "page":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
        raw_page_id = payload.get("page_id")
        if not raw_page_id:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Page not found in token")
        try:
            page_id = uuid.UUID(raw_page_id)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid page ID in token")
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token required")

    # Check job exists and belongs to page
    temp_job = job_tracker_service.get_job(db, job_id)
    if not temp_job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    if temp_job.page_id != page_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your job")

    status_data = get_job_status(job_id, db)
    if not status_data:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    logger.info(f"[PAGE JOB STATUS] Returning: status={status_data['status']}, processed={status_data['processed_items']}")
    return status_data


@router.get("/admin/jobs/{job_id}")
def get_admin_job_status(job_id: uuid.UUID, token: str = Query(None),
                        db: Session = Depends(get_db)):
    """Get status of admin's job. Admin can view any job.

    Frontend should poll this every 2 seconds.
    """
    logger.info(f"[JOB STATUS] Poll request for job {job_id}")

    if token:
        payload = verify_token(token)
        if not payload or payload.get("type") != "admin":
            logger.warning(f"[JOB STATUS] Invalid token")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
        admin_email = payload.get("email")
        if not admin_email:
            logger.warning(f"[JOB STATUS] Admin not in token")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin not found in token")
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token required")

    status_data = get_job_status(job_id, db)
    if not status_data:
        logger.error(f"[JOB STATUS] Job {job_id} not found")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    logger.info(f"[JOB STATUS] Returning: status={status_data['status']}, processed={status_data['processed_items']}, failed={status_data['failed_items']}")
    return status_data


@router.get("/page/jobs/latest")
def get_latest_page_job(page: models.Page = Depends(get_current_page),
                        db: Session = Depends(get_db)):
    """Get the most recent job for this page owner."""
    job = job_tracker_service.get_latest_job_for_page(db, page.id, "page_submit")
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No recent jobs")

    return {
        "job_id": str(job.id),
        "status": job.status,
        "total_items": job.total_items,
        "processed_items": job.processed_items,
        "failed_items": job.failed_items,
        "created_at": job.created_at.isoformat()
    }
