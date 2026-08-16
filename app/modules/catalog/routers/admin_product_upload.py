"""Product upload review workflow for admins.

Workflow:
1. Admin views pending submissions (submitted_for_review)
2. Admin opens product details (status → under_review)
3. Admin reviews product data
4. Admin approves (triggers enrichment + embedding + DB insertion + LLM activation)
   OR rejects with reason (page owner can fix and resubmit)

Background enrichment uses batch orchestrator with:
- Concurrency control (max 4 parallel)
- Rate limiting (10 LLM calls/min)
- Error classification (transient vs permanent)
- Auto-rejection on permanent errors
"""
import uuid
import logging
import asyncio
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks
from sqlalchemy.orm import Session
from app.core.database import get_db, SessionLocal
from app.core.auth import get_current_admin
from app import models, schemas
from app.modules.catalog.repositories import product_upload_repo
from app.core.api_response import ok
from app.modules.catalog.services import job_tracker_service
from app.modules.catalog.services.intelligent_batch_processor import split_into_optimal_batches
from app.modules.catalog.services.batch_enrichment_orchestrator import get_orchestrator

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/product-uploads", tags=["admin-uploads"])


@router.get("/pending")
def list_pending_submissions(offset: int = 0, limit: int = 20, admin: models.Admin = Depends(get_current_admin),
                             db: Session = Depends(get_db)):
    """List product submissions waiting for admin review with estimated tokens/costs.

    Only shows: submitted_for_review, under_review (opened by other admins)
    Includes estimated token counts and costs for each product.
    """
    from sqlalchemy import and_
    from app.modules.catalog.services.token_estimator import estimate_product_tokens

    submissions = db.query(models.ProductUpload).filter(
        and_(
            models.ProductUpload.submission_status.in_(["submitted_for_review", "under_review"]),
        )
    ).order_by(models.ProductUpload.created_at.desc()).offset(offset).limit(limit).all()

    results = []
    for u in submissions:
        # Build response data dict from model
        data = schemas.ProductUploadResponse.model_validate(u).model_dump()
        print(f"[DEBUG] Processing {u.product_name}: status={u.submission_status}", flush=True)

        # Calculate estimated tokens/costs if not yet approved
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
                print(f"[ESTIMATE OK] {u.product_name}: tokens={estimate['estimated_tokens']}, usd={estimate['estimated_cost_usd']}, bdt={estimate['estimated_cost_bdt']}", flush=True)
                logger.info(f"[ESTIMATE] {u.product_name}: {estimate['estimated_tokens']} tokens | ${estimate['estimated_cost_usd']:.6f} USD | ৳{estimate['estimated_cost_bdt']:.2f}")
            except Exception as e:
                print(f"[ESTIMATE ERROR] {u.id}: {e}", flush=True)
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
    Shows: product data, validation status, rejection reason (if previously rejected)
    """
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")

    # Mark as "under_review" when admin opens it
    if upload.submission_status == "submitted_for_review":
        upload.submission_status = "under_review"
        db.commit()
        db.refresh(upload)

    return ok(
        schemas.ProductUploadResponse.model_validate(upload),
        "Submission details. Review and approve or reject."
    )


def _approve_background(job_id: uuid.UUID, upload_id: uuid.UUID, admin_id: uuid.UUID):
    """Background job: approve and enrich single product using batch orchestrator."""
    logger.info(f"[APPROVE] Background job {job_id} started for upload {upload_id}")

    db = SessionLocal()
    try:
        # Mark job as processing
        job_tracker_service.mark_job_processing(db, job_id)

        # Fetch and validate upload
        upload = product_upload_repo.get_by_id(db, upload_id)
        if not upload:
            logger.error(f"[APPROVE] Upload {upload_id} not found")
            job_tracker_service.update_item_status(db, job_id, str(upload_id), "failed", "Upload not found")
            job_tracker_service.mark_job_failed(db, job_id, "Upload not found")
            return

        # Mark as approved (before enrichment)
        upload.submission_status = "approved"
        upload.approval_status = "approved"
        upload.admin_id = admin_id
        upload.approved_at = datetime.utcnow()
        db.commit()
        logger.info(f"[APPROVE] Marked {upload_id} as approved")

        # Run enrichment via orchestrator (single product = one batch)
        orchestrator = get_orchestrator(db)

        # Run async orchestrator in sync context
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            stats = loop.run_until_complete(
                orchestrator.enrich_batch([upload], job_id, batch_index=0)
            )
            logger.info(f"[APPROVE] Enrichment complete: {stats}")

            # Mark job as completed (orchestrator handles per-item status)
            if stats["failed"] == 0:
                job_tracker_service.mark_job_completed(db, job_id)
            else:
                job_tracker_service.mark_job_failed(db, job_id, "Enrichment failed")
        finally:
            loop.close()

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[APPROVE] Fatal error: {error_msg}", exc_info=True)
        job_tracker_service.mark_job_failed(db, job_id, error_msg)
    finally:
        db.close()


@router.post("/{upload_id}/approve")
def approve_upload(upload_id: uuid.UUID, req: schemas.ProductUploadApproveRequest,
                   background_tasks: BackgroundTasks,
                   admin: models.Admin = Depends(get_current_admin),
                   db: Session = Depends(get_db)):
    """Approve a submission for enrichment + embedding + insertion.

    Returns job_id for progress polling.
    Enrichment happens in background. Frontend should poll /admin/jobs/{job_id} every 2s.
    """
    logger.info(f"[APPROVE] Starting approval for upload {upload_id} by admin {admin.email}")

    try:
        upload = product_upload_repo.get_by_id(db, upload_id)
        if not upload:
            logger.error(f"[APPROVE] Upload {upload_id} not found")
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")

        if upload.submission_status not in ["under_review", "submitted_for_review"]:
            logger.error(f"[APPROVE] Cannot approve upload {upload_id} in status {upload.submission_status}")
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                              detail=f"Cannot approve product in '{upload.submission_status}' status")

        # Create job tracker for single approval
        job = job_tracker_service.create_job(db, "admin_approve", upload.page_id, [upload_id], admin.id)
        logger.info(f"[APPROVE] Job {job.id} created for upload {upload_id}")

        # Start background job
        background_tasks.add_task(_approve_background, job.id, upload_id, admin.id)
        logger.info(f"[APPROVE] Background task started for job {job.id}")

        return ok(
            {"job_id": str(job.id)},
            f"✅ Approval started! Track progress via polling at /api/admin/jobs/{job.id}"
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[APPROVE] Unexpected error for upload {upload_id}: {type(e).__name__}: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Approval failed: {str(e)}")


@router.post("/{upload_id}/reject")
def reject_upload(upload_id: uuid.UUID, req: schemas.ProductUploadRejectRequest,
                  admin: models.Admin = Depends(get_current_admin),
                  db: Session = Depends(get_db)):
    """Reject a submission with feedback. Page owner can then fix and resubmit.

    Status changes: under_review → rejected
    Page owner can edit and resubmit once in 'rejected' status.
    """
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")

    if upload.submission_status not in ["under_review", "submitted_for_review"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                          detail=f"Cannot reject product in '{upload.submission_status}' status")

    if not req.rejection_reason or not req.rejection_reason.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                          detail="Rejection reason is required")

    # Mark as rejected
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


def _bulk_approve_background(job_id: uuid.UUID, upload_ids: list, admin_id: uuid.UUID):
    """Background job: approve and enrich multiple products with intelligent batching & orchestrator."""
    logger.info(f"[BULK APPROVE] Job {job_id} started with {len(upload_ids)} uploads")

    db = SessionLocal()
    try:
        # Mark job as processing
        job_tracker_service.mark_job_processing(db, job_id)

        # Fetch and validate uploads
        logger.info(f"[BULK APPROVE] Fetching {len(upload_ids)} uploads")
        uploads = [product_upload_repo.get_by_id(db, uid) for uid in upload_ids]
        uploads = [u for u in uploads if u]  # Filter out None values
        logger.info(f"[BULK APPROVE] Found {len(uploads)} uploads")

        if not uploads:
            job_tracker_service.mark_job_failed(db, job_id, "No valid uploads found")
            return

        # Validate all uploads can be approved
        invalid = [u for u in uploads if u.submission_status not in ["under_review", "submitted_for_review"]]
        if invalid:
            error_msg = f"{len(invalid)} uploads in invalid status"
            logger.error(f"[BULK APPROVE] {error_msg}")
            for u in invalid:
                job_tracker_service.update_item_status(db, job_id, str(u.id), "failed", error_msg)
            uploads = [u for u in uploads if u not in invalid]

        # Mark all uploads as approved (before enrichment)
        for upload in uploads:
            upload.submission_status = "approved"
            upload.approval_status = "approved"
            upload.admin_id = admin_id
            upload.approved_at = datetime.utcnow()
        db.commit()
        logger.info(f"[BULK APPROVE] Marked {len(uploads)} uploads as approved")

        # Split into intelligent batches (token-aware)
        batches = split_into_optimal_batches(uploads)
        logger.info(f"[BULK APPROVE] Split into {len(batches)} batches")

        # Run enrichment via orchestrator (async)
        orchestrator = get_orchestrator(db)

        # Run async orchestrator in sync context
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            stats = loop.run_until_complete(
                orchestrator.enrich_multiple_batches(batches, job_id, max_retries=3)
            )
            logger.info(f"[BULK APPROVE] Enrichment complete: {stats}")

            # Mark job as completed (orchestrator handles per-item status)
            job_tracker_service.mark_job_completed(db, job_id)
        finally:
            loop.close()

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[BULK APPROVE FATAL] {error_msg}", exc_info=True)
        job_tracker_service.mark_job_failed(db, job_id, error_msg)
    finally:
        db.close()


@router.post("/bulk-approve")
def bulk_approve_uploads(payload: dict, background_tasks: BackgroundTasks,
                        admin: models.Admin = Depends(get_current_admin),
                        db: Session = Depends(get_db)):
    """Bulk approve multiple products for enrichment + embedding sequentially.

    Uses intelligent batching to avoid token limit errors.
    Process happens in background. Frontend should poll /api/admin/jobs/{job_id} every 2s.

    Request body: { "upload_ids": ["id1", "id2", "id3"] }
    """
    upload_ids = payload.get("upload_ids", [])
    if not upload_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No upload IDs provided")

    # Convert string IDs to UUIDs
    try:
        upload_ids = [uuid.UUID(id) for id in upload_ids]
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid upload ID format")

    # Quick validation: check if uploads exist and are in valid status
    uploads = [product_upload_repo.get_by_id(db, uid) for uid in upload_ids]
    invalid_count = sum(1 for u in uploads if not u or u.submission_status not in ["under_review", "submitted_for_review"])
    if invalid_count > 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                          detail=f"{invalid_count} uploads not found or not in reviewable status")

    # Create job tracker
    job = job_tracker_service.create_job(db, "admin_approve", uploads[0].page_id, upload_ids, admin.id)

    # Start background job
    background_tasks.add_task(_bulk_approve_background, job.id, upload_ids, admin.id)

    logger.info(f"[BULK APPROVE STARTED] Admin {admin.id} starting job {job.id} with {len(upload_ids)} products")

    return ok(
        {
            "job_id": str(job.id),
            "approved_count": len(upload_ids)
        },
        f"✅ Bulk approval started! Track progress via SSE at /api/admin/jobs/{job.id}/stream"
    )
