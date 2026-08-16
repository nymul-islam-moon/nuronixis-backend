"""Product upload review workflow for admins.

Workflow:
1. Admin views pending submissions (submitted_for_review)
2. Admin opens product details (status → under_review)
3. Admin approves → job enqueued on ARQ (Redis-backed). Worker container
   runs enrichment + embedding + Product insert; SSE endpoints report
   progress via JobTracker.
4. Admin can reject with a reason; page owner edits + resubmits.

S7.M1 pivot: previously ran enrichment inline via FastAPI BackgroundTasks
plus a sync-context event-loop shim. Now: API enqueues an ARQ job; the
`arq-worker` container consumes it. JobTracker + SSE stay unchanged so
the frontend contract is identical.
"""
import uuid
import logging
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.auth import get_current_admin
from app import models, schemas
from app.modules.catalog.repositories import product_upload_repo
from app.core.api_response import ok
from app.modules.catalog.services import job_tracker_service, product_upload_service
from app.integrations.arq_queue import get_arq_pool

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/product-uploads", tags=["admin-uploads"])


@router.get("/pending")
def list_pending_submissions(offset: int = 0, limit: int = 20, admin: models.Admin = Depends(get_current_admin),
                             db: Session = Depends(get_db)):
    """List product submissions waiting for admin review with estimated tokens/costs.

    Only shows: submitted_for_review, under_review (opened by other admins)
    Includes estimated token counts and costs for each product.
    """
    from app.modules.catalog.services.token_estimator import estimate_product_tokens

    submissions = product_upload_service.list_awaiting_review(db, offset=offset, limit=limit)

    results = []
    for u in submissions:
        data = schemas.ProductUploadResponse.model_validate(u).model_dump()

        if u.submission_status in ["submitted_for_review", "under_review"]:
            try:
                estimate = estimate_product_tokens(
                    u.product_name or "",
                    u.category or "",
                    u.description or ""
                )
                data['estimated_tokens'] = estimate['estimated_tokens']
                data['estimated_cost_usd'] = estimate['estimated_cost_usd']
                data['estimated_cost_bdt'] = estimate['estimated_cost_bdt']
            except Exception as e:
                logger.error(f"Failed to estimate tokens for upload {u.id}: {e}")

        results.append(data)

    return ok(
        results,
        f"Found {len(submissions)} submissions pending review."
    )


@router.get("/{upload_id}")
def get_upload_details(upload_id: uuid.UUID, admin: models.Admin = Depends(get_current_admin),
                       db: Session = Depends(get_db)):
    """View full details of a submission for review.

    Changes status: submitted_for_review → under_review (only on first view)
    """
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")

    if upload.submission_status == "submitted_for_review":
        upload.submission_status = "under_review"
        db.commit()
        db.refresh(upload)

    return ok(
        schemas.ProductUploadResponse.model_validate(upload),
        "Submission details. Review and approve or reject."
    )


@router.post("/{upload_id}/approve")
async def approve_upload(upload_id: uuid.UUID, req: schemas.ProductUploadApproveRequest,
                         admin: models.Admin = Depends(get_current_admin),
                         db: Session = Depends(get_db)):
    """Approve a submission for enrichment + embedding + insertion.

    Enqueues an ARQ job; enrichment runs in the arq-worker container. The
    response shape (`{job_id}`) is identical to the pre-S7.M1 contract so
    the frontend SSE / ApprovalProgressBar keep working unchanged.
    """
    logger.info(f"[APPROVE] upload={upload_id} admin={admin.email}")

    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")

    if upload.submission_status not in ["under_review", "submitted_for_review"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot approve product in '{upload.submission_status}' status",
        )

    job = job_tracker_service.create_job(
        db, "admin_approve", upload.page_id, [upload_id], admin.id,
    )
    logger.info(f"[APPROVE] job={job.id} created for upload {upload_id}")

    pool = await get_arq_pool()
    await pool.enqueue_job(
        "enrich_upload_task",
        str(job.id),
        str(upload_id),
        str(admin.id),
    )
    logger.info(f"[APPROVE] enqueued enrich_upload_task job={job.id}")

    return ok(
        {"job_id": str(job.id)},
        f"✅ Approval queued. Track progress at /api/admin/jobs/{job.id}/stream",
    )


@router.post("/{upload_id}/reject")
def reject_upload(upload_id: uuid.UUID, req: schemas.ProductUploadRejectRequest,
                  admin: models.Admin = Depends(get_current_admin),
                  db: Session = Depends(get_db)):
    """Reject a submission with feedback. Page owner can then fix and resubmit."""
    from datetime import datetime
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")

    if upload.submission_status not in ["under_review", "submitted_for_review"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                          detail=f"Cannot reject product in '{upload.submission_status}' status")

    if not req.rejection_reason or not req.rejection_reason.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                          detail="Rejection reason is required")

    upload.submission_status = "rejected"
    upload.approval_status = "rejected"
    upload.rejection_reason = req.rejection_reason
    upload.admin_id = admin.id
    upload.rejected_at = datetime.utcnow()
    db.commit()
    db.refresh(upload)

    return ok(
        schemas.ProductUploadResponse.model_validate(upload),
        f"✗ Rejected with feedback. Page owner can now edit and resubmit."
    )


@router.post("/bulk-approve")
async def bulk_approve_uploads(payload: dict,
                               admin: models.Admin = Depends(get_current_admin),
                               db: Session = Depends(get_db)):
    """Bulk approve multiple products.

    Enqueues a single ARQ bulk job; the worker splits into intelligent
    batches internally. Response shape (`{job_id, approved_count}`) is
    identical to the pre-S7.M1 contract.

    Request body: { "upload_ids": ["id1", "id2", "id3"] }
    """
    upload_ids = payload.get("upload_ids", [])
    if not upload_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No upload IDs provided")

    try:
        upload_ids = [uuid.UUID(id) for id in upload_ids]
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid upload ID format")

    uploads = [product_upload_repo.get_by_id(db, uid) for uid in upload_ids]
    invalid_count = sum(
        1 for u in uploads
        if not u or u.submission_status not in ["under_review", "submitted_for_review"]
    )
    if invalid_count > 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{invalid_count} uploads not found or not in reviewable status",
        )

    job = job_tracker_service.create_job(
        db, "admin_approve", uploads[0].page_id, upload_ids, admin.id,
    )

    pool = await get_arq_pool()
    await pool.enqueue_job(
        "enrich_bulk_task",
        str(job.id),
        [str(uid) for uid in upload_ids],
        str(admin.id),
    )
    logger.info(f"[BULK APPROVE] enqueued enrich_bulk_task job={job.id} "
                f"count={len(upload_ids)} admin={admin.id}")

    return ok(
        {
            "job_id": str(job.id),
            "approved_count": len(upload_ids),
        },
        f"✅ Bulk approval queued. Track progress at /api/admin/jobs/{job.id}/stream",
    )
