"""Job status polling & SSE streaming endpoints for tracking bulk submissions/approvals."""
import uuid
import json
import logging
import asyncio
from fastapi import APIRouter, Depends, HTTPException, Request, status, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from app.core.database import get_db, SessionLocal
from app.core.auth import get_current_page, get_current_admin, admin_from_query_token, page_from_query_token
from app import models
from app.constants import JobTrackerStatus
from app.modules.catalog.services import job_tracker_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["job-tracking"])


def _bearer_or_query(request: Request, token: str | None) -> str | None:
    """The login token for a job poll: the Authorization header (preferred — a
    token in the URL ends up in access logs and browser history), or the
    deprecated ?token= form while browser tabs opened before this change refresh."""
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip() or None
    return token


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
    products = job_tracker_service.product_counts(job.items_progress)
    if products is not None:
        data.update(products)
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
def get_page_job_status(job_id: uuid.UUID, request: Request, token: str = Query(None),
                       db: Session = Depends(get_db)):
    """Get status of page owner's job.

    Auth: `Authorization: Bearer <page token>` (the `?token=` query form is a
    deprecated fallback). Frontend should poll this every 2 seconds.
    """
    logger.info(f"[PAGE JOB STATUS] Poll request for job {job_id}")

    # Same checks as get_current_page: access token only, current session_epoch.
    page_id = page_from_query_token(db, _bearer_or_query(request, token)).id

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
def get_admin_job_status(job_id: uuid.UUID, request: Request, token: str = Query(None),
                        db: Session = Depends(get_db)):
    """Get status of admin's job. Admin can view any job.
    Auth: `Authorization: Bearer <admin token>` (`?token=` is a deprecated fallback).

    Frontend should poll this every 2 seconds.
    """
    logger.info(f"[JOB STATUS] Poll request for job {job_id}")

    # Same checks as get_current_admin: access token only, admin must exist.
    admin_from_query_token(db, _bearer_or_query(request, token))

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
# Real-time progress updates (sub-1 second latency).
#
# S9 — auth: the client first trades its Bearer token for a one-time ticket
# (POST .../stream-ticket) and opens EventSource with ?ticket=. The legacy
# ?token= (access tokens only, see N1) still works for one release so the
# backend can deploy before the frontend.
#
# S9 — DB: the stream never holds the request's session. Auth and the
# ownership check use a short session that is closed before streaming, and
# every poll tick opens and closes its own.

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


@router.post("/page/jobs/{job_id}/stream-ticket")
async def issue_page_stream_ticket(
    job_id: uuid.UUID,
    page: models.Page = Depends(get_current_page),
    db: Session = Depends(get_db),
):
    from app.core.api_response import ok
    from app.integrations import stream_tickets
    job = job_tracker_service.get_job(db, job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    if job.page_id != page.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your job")
    ticket = await stream_tickets.issue("page", str(page.id), str(job_id))
    return ok({"ticket": ticket, "expires_in": stream_tickets.TICKET_TTL_SECONDS}, "Stream ticket issued")


@router.post("/admin/jobs/{job_id}/stream-ticket")
async def issue_admin_stream_ticket(
    job_id: uuid.UUID,
    admin: models.Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    from app.core.api_response import ok
    from app.integrations import stream_tickets
    if not job_tracker_service.get_job(db, job_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    ticket = await stream_tickets.issue("admin", admin.email, str(job_id))
    return ok({"ticket": ticket, "expires_in": stream_tickets.TICKET_TTL_SECONDS}, "Stream ticket issued")


async def _authorize_stream(kind: str, job_id: uuid.UUID, ticket: str | None, token: str | None) -> None:
    """Raise 401/403/404 unless the caller may stream this job."""
    from app.integrations import stream_tickets
    if ticket:
        claims = await stream_tickets.consume(ticket)
        if not claims or claims.get("kind") != kind or claims.get("job_id") != str(job_id):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired stream ticket")
        return  # ownership was checked when the ticket was issued

    def _check_token() -> None:
        db = SessionLocal()
        try:
            if kind == "page":
                page_id = page_from_query_token(db, token).id
                job = job_tracker_service.get_job(db, job_id)
                if not job:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
                if job.page_id != page_id:
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your job")
            else:
                admin_from_query_token(db, token)
                if not job_tracker_service.get_job(db, job_id):
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
        finally:
            db.close()

    await asyncio.to_thread(_check_token)


def _job_snapshot(job_id: uuid.UUID):
    """(updated_at, status, progress_payload, final_payload) or None — read
    on a session that is closed before returning."""
    db = SessionLocal()
    try:
        job = job_tracker_service.get_job(db, job_id)
        if not job:
            return None
        return job.updated_at, job.status, _build_job_data(job), _build_job_data(job, final=True)
    finally:
        db.close()


# S9c — wait for a pub/sub "changed" signal instead of polling; re-check the
# row anyway every _FALLBACK_RECHECK_S in case a notification was missed.
_FALLBACK_RECHECK_S = 5.0
_IDLE_TIMEOUT_S = 300.0


async def _job_event_stream(job_id: uuid.UUID, tag: str):
    """Generate SSE events for job progress."""
    import time
    from app.integrations import job_progress_bus

    pubsub = None
    try:
        pubsub = await job_progress_bus.subscribe(job_id)
    except Exception as e:  # Redis down → plain polling at the fallback rate
        logger.warning(f"[SSE {tag}] pub/sub unavailable for job {job_id}: {e}")

    last_update_time = None
    last_change_at = time.monotonic()
    first = True
    try:
        while True:
            try:
                if not first:
                    if pubsub is not None:
                        await pubsub.get_message(ignore_subscribe_messages=True, timeout=_FALLBACK_RECHECK_S)
                    else:
                        await asyncio.sleep(_FALLBACK_RECHECK_S)
                first = False

                snap = await asyncio.to_thread(_job_snapshot, job_id)
                if snap is None:
                    yield f"data: {json.dumps({'status': 'error', 'message': 'Job not found'})}\n\n"
                    break
                updated_at, job_status, progress, final_payload = snap

                # Send update if job changed
                if updated_at != last_update_time:
                    yield f"data: {json.dumps(progress)}\n\n"
                    last_update_time = updated_at
                    last_change_at = time.monotonic()

                # Stop streaming when job is done — send full data so frontend has processed_items
                if job_status in (JobTrackerStatus.COMPLETED, JobTrackerStatus.FAILED):
                    logger.info(
                        f"[SSE {tag}] Job {job_id} done: status={job_status} "
                        f"processed={final_payload['processed_items']}/{final_payload['total_items']}"
                    )
                    yield f"data: {json.dumps(final_payload)}\n\n"
                    break

                if time.monotonic() - last_change_at > _IDLE_TIMEOUT_S:
                    logger.warning(f"[SSE {tag}] Job {job_id} timeout after 5 minutes")
                    yield f"data: {json.dumps({'status': 'timeout'})}\n\n"
                    break

            except Exception as e:
                logger.error(f"[SSE {tag}] Error streaming job {job_id}: {e}")
                yield f"data: {json.dumps({'status': 'error', 'message': str(e)})}\n\n"
                break
    finally:
        if pubsub is not None:
            try:
                await pubsub.unsubscribe()
                await pubsub.aclose()
            except Exception:
                pass


@router.get("/page/jobs/{job_id}/stream")
async def stream_page_job_progress(
    job_id: uuid.UUID,
    ticket: str = Query(None),
    token: str = Query(None),
):
    """SSE stream of page owner's job progress.

    Client: POST /api/page/jobs/{job_id}/stream-ticket (Bearer), then
    new EventSource('/api/page/jobs/{job_id}/stream?ticket=...')
    """
    await _authorize_stream("page", job_id, ticket, token)
    return StreamingResponse(_job_event_stream(job_id, "PAGE"), media_type="text/event-stream", headers=_SSE_HEADERS)


@router.get("/admin/jobs/{job_id}/stream")
async def stream_admin_job_progress(
    job_id: uuid.UUID,
    ticket: str = Query(None),
    token: str = Query(None),
):
    """SSE stream of admin's job progress.

    Client: POST /api/admin/jobs/{job_id}/stream-ticket (Bearer), then
    new EventSource('/api/admin/jobs/{job_id}/stream?ticket=...')
    """
    await _authorize_stream("admin", job_id, ticket, token)
    return StreamingResponse(_job_event_stream(job_id, "ADMIN"), media_type="text/event-stream", headers=_SSE_HEADERS)
