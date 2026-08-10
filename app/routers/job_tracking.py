"""SSE endpoint for real-time job tracking (bulk submissions/approvals)."""
import uuid
import logging
import json
import asyncio
from fastapi import APIRouter, Depends, HTTPException, status, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from app.database import get_db, SessionLocal
from app.auth import get_current_page, get_current_admin, verify_token
from app import models
from app.services import job_tracker_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["job-tracking"])


def event_stream(job_id: uuid.UUID, page_id: uuid.UUID = None, admin_id: str = None):
    """Stream job progress updates as Server-Sent Events."""
    db = SessionLocal()
    try:
        import time
        while True:
            try:
                job = job_tracker_service.get_job(db, job_id)
                if not job:
                    yield f"data: {json.dumps({'error': 'Job not found'})}\n\n"
                    break

                # Send current state
                data = {
                    "job_id": str(job.id),
                    "status": job.status,
                    "total_items": job.total_items,
                    "processed_items": job.processed_items,
                    "failed_items": job.failed_items,
                    "progress_percent": round((job.processed_items + job.failed_items) / job.total_items * 100) if job.total_items > 0 else 0,
                    "items_progress": job.items_progress,
                    "error_message": job.error_message
                }
                yield f"data: {json.dumps(data)}\n\n"

                # If job is done, close the stream
                if job.status in ["completed", "failed"]:
                    break

                time.sleep(0.2)  # Check every 200ms for smoother progress updates
            except Exception as e:
                logger.error(f"Error in SSE stream: {e}")
                yield f"data: {json.dumps({'error': str(e)})}\n\n"
                break
    finally:
        db.close()


@router.get("/page/jobs/{job_id}/stream")
def stream_page_job_progress(job_id: uuid.UUID, token: str = Query(None),
                             db: Session = Depends(get_db)):
    """Stream progress of page owner's bulk submission job via SSE.

    Accepts auth via query param (token) for EventSource compatibility.
    """
    # Verify token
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

    # Verify job belongs to page
    job = job_tracker_service.get_job(db, job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    if job.page_id != page_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your job")

    return StreamingResponse(
        event_stream(job_id, page_id=page_id),
        media_type="text/event-stream"
    )


@router.get("/admin/jobs/{job_id}/stream")
def stream_admin_job_progress(job_id: uuid.UUID, token: str = Query(None),
                              db: Session = Depends(get_db)):
    """Stream progress of admin's bulk approval job via SSE.

    Accepts auth via query param (token) for EventSource compatibility.
    Admin can view any job (not restricted to their own).
    """
    # Verify token
    if token:
        payload = verify_token(token)
        if not payload or payload.get("type") != "admin":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
        admin_email = payload.get("email")
        if not admin_email:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin not found in token")
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token required")

    # Verify job exists
    job = job_tracker_service.get_job(db, job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    return StreamingResponse(
        event_stream(job_id, admin_id=admin_email),
        media_type="text/event-stream"
    )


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
