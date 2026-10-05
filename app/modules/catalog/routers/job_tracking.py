"""Job status polling & SSE streaming endpoints for tracking bulk submissions/approvals."""
import uuid
import json
import logging
import asyncio
import time
from fastapi import APIRouter, Depends, HTTPException, status, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.auth import get_current_page, get_current_admin, verify_token
from app import models
from app.constants import JobTrackerStatus
from app.modules.catalog.services import job_tracker_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["job-tracking"])


def _build_job_data(job, final: bool = False) -> dict:
    """Build full job status payload — same shape for polling, SSE updates, and SSE final event."""
    percent = (
        round((job.processed_items + job.failed_items) / job.total_items * 100)
        if job.total_items > 0 else 0
    )
    data = {
        "job_id": str(job.id),
        "status": job.status,
        "total_items": job.total_items,
        "processed_items": job.processed_items,
        "failed_items": job.failed_items,
        "progress_percent": 100 if (final and job.status == JobTrackerStatus.COMPLETED) else percent,
        "items_progress": job.items_progress,
        "error_message": job.error_message,
    }
    if final:
        data["status"] = "done"
        data["final_status"] = job.status
    return data


def get_job_status(job_id: uuid.UUID, db: Session):
    """Get current job status for polling - always fresh from DB."""
    db.expire_all()

    job = job_tracker_service.get_job(db, job_id)
    if not job:
        logger.warning(f"[JOB STATUS] Job {job_id} not found")
        return None

    return _build_job_data(job)


@router.get("/page/jobs/{job_id:uuid}")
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


@router.get("/admin/jobs/active")
def get_active_admin_jobs(
    page_id: str = Query(None),
    admin: models.Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Return all pending/processing jobs, optionally filtered by page_id.

    Used by the frontend to restore progress bars after navigation or page refresh.
    """
    scoped_page_id: uuid.UUID | None = None
    if page_id:
        try:
            scoped_page_id = uuid.UUID(page_id)
        except ValueError:
            scoped_page_id = None
    jobs = job_tracker_service.list_active_jobs(db, page_id=scoped_page_id, limit=10)
    result = []
    for j in jobs:
        d = _build_job_data(j)
        d["page_id"] = str(j.page_id)
        result.append(d)
    return result


@router.delete("/admin/jobs/{job_id}")
def delete_admin_job(
    job_id: uuid.UUID,
    admin: models.Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Delete a completed or failed job record (cleanup after dismiss)."""
    from app.core.api_response import ok
    job = job_tracker_service.get_job(db, job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    if job.status in (JobTrackerStatus.PENDING, JobTrackerStatus.PROCESSING):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot delete an active job")
    job_tracker_service.delete_job(db, job)
    return ok(None, "Job record deleted")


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


# ============ SSE STREAMING ENDPOINTS ============
# Real-time progress updates (sub-1 second latency)


@router.get("/page/jobs/{job_id}/stream")
async def stream_page_job_progress(
    job_id: uuid.UUID,
    token: str = Query(None),
    db: Session = Depends(get_db)
):
    """SSE stream of page owner's job progress (real-time updates, sub-1 second latency).

    Returns: Server-Sent Events stream
    Client subscribes: new EventSource('/api/page/jobs/{job_id}/stream?token=...')
    """
    # Auth check
    if token:
        payload = verify_token(token)
        if not payload or payload.get("type") != "page":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
        raw_page_id = payload.get("page_id")
        if not raw_page_id:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Page not found")
        try:
            page_id = uuid.UUID(raw_page_id)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid page ID")
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token required")

    # Verify job ownership
    job = job_tracker_service.get_job(db, job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    if job.page_id != page_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your job")

    async def event_generator():
        """Generate SSE events for job progress."""
        last_update_time = None
        retry_count = 0

        while True:
            try:
                # Poll DB for updates (every 500ms = low latency feel)
                await asyncio.sleep(0.5)

                db.expire_all()  # Force fresh query
                job = job_tracker_service.get_job(db, job_id)

                if not job:
                    yield f"data: {json.dumps({'status': 'error', 'message': 'Job not found'})}\n\n"
                    break

                # Send update if job changed
                if job.updated_at != last_update_time:
                    data = {
                        "job_id": str(job.id),
                        "status": job.status,
                        "total_items": job.total_items,
                        "processed_items": job.processed_items,
                        "failed_items": job.failed_items,
                        "progress_percent": round(
                            (job.processed_items + job.failed_items) / job.total_items * 100
                        ) if job.total_items > 0 else 0,
                        "items_progress": job.items_progress,
                        "error_message": job.error_message,
                    }
                    yield f"data: {json.dumps(data)}\n\n"
                    last_update_time = job.updated_at
                    retry_count = 0
                else:
                    retry_count += 1

                # Stop streaming when job is done — send full data so frontend has processed_items
                if job.status in (JobTrackerStatus.COMPLETED, JobTrackerStatus.FAILED):
                    final_payload = _build_job_data(job, final=True)
                    logger.info(
                        f"[SSE PAGE] Job {job_id} done: status={job.status} "
                        f"processed={job.processed_items}/{job.total_items}"
                    )
                    yield f"data: {json.dumps(final_payload)}\n\n"
                    break

                if retry_count > 600:
                    logger.warning(f"[SSE PAGE] Job {job_id} timeout after 5 minutes")
                    yield f"data: {json.dumps({'status': 'timeout'})}\n\n"
                    break

            except Exception as e:
                logger.error(f"[SSE PAGE] Error streaming job {job_id}: {e}")
                yield f"data: {json.dumps({'status': 'error', 'message': str(e)})}\n\n"
                break

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )


@router.get("/admin/jobs/{job_id}/stream")
async def stream_admin_job_progress(
    job_id: uuid.UUID,
    token: str = Query(None),
    db: Session = Depends(get_db)
):
    """SSE stream of admin's job progress (real-time updates, sub-1 second latency).

    Returns: Server-Sent Events stream
    Client subscribes: new EventSource('/api/admin/jobs/{job_id}/stream?token=...')
    """
    # Auth check
    if token:
        payload = verify_token(token)
        if not payload or payload.get("type") != "admin":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
        admin_email = payload.get("email")
        if not admin_email:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin not found")
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token required")

    # Verify job exists
    job = job_tracker_service.get_job(db, job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    async def event_generator():
        """Generate SSE events for job progress."""
        last_update_time = None
        retry_count = 0

        while True:
            try:
                # Poll DB for updates (every 500ms = low latency feel)
                await asyncio.sleep(0.5)

                db.expire_all()  # Force fresh query
                job = job_tracker_service.get_job(db, job_id)

                if not job:
                    yield f"data: {json.dumps({'status': 'error', 'message': 'Job not found'})}\n\n"
                    break

                # Send update if job changed
                if job.updated_at != last_update_time:
                    data = {
                        "job_id": str(job.id),
                        "status": job.status,
                        "total_items": job.total_items,
                        "processed_items": job.processed_items,
                        "failed_items": job.failed_items,
                        "progress_percent": round(
                            (job.processed_items + job.failed_items) / job.total_items * 100
                        ) if job.total_items > 0 else 0,
                        "items_progress": job.items_progress,
                        "error_message": job.error_message,
                    }
                    yield f"data: {json.dumps(data)}\n\n"
                    last_update_time = job.updated_at
                    retry_count = 0
                else:
                    retry_count += 1

                # Stop streaming when job is done — send full data so frontend has processed_items
                if job.status in (JobTrackerStatus.COMPLETED, JobTrackerStatus.FAILED):
                    final_payload = _build_job_data(job, final=True)
                    logger.info(
                        f"[SSE ADMIN] Job {job_id} done: status={job.status} "
                        f"processed={job.processed_items}/{job.total_items}"
                    )
                    yield f"data: {json.dumps(final_payload)}\n\n"
                    break

                if retry_count > 600:
                    logger.warning(f"[SSE ADMIN] Job {job_id} timeout after 5 minutes")
                    yield f"data: {json.dumps({'status': 'timeout'})}\n\n"
                    break

            except Exception as e:
                logger.error(f"[SSE ADMIN] Error streaming job {job_id}: {e}")
                yield f"data: {json.dumps({'status': 'error', 'message': str(e)})}\n\n"
                break

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )
