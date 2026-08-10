"""Product upload review workflow for admins.

Workflow:
1. Admin views pending submissions (submitted_for_review)
2. Admin opens product details (status → under_review)
3. Admin reviews product data
4. Admin approves (triggers enrichment + embedding + DB insertion + LLM activation)
   OR rejects with reason (page owner can fix and resubmit)
"""
import uuid
import logging
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks
from sqlalchemy.orm import Session
from app.database import get_db, SessionLocal
from app.auth import get_current_admin
from app import models, schemas
from app.repositories import product_upload_repo
from app.api_response import ok
from app.services import job_tracker_service
from app.services.intelligent_batch_processor import split_into_optimal_batches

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
    from app.services.token_estimator import estimate_product_tokens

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
    """Background job: approve and enrich single product."""
    print(f"[APPROVE BACKGROUND] Starting job {job_id}", flush=True)
    logger.info(f"[APPROVE BACKGROUND] Starting job {job_id}")

    db = SessionLocal()
    try:
        job_tracker_service.mark_job_processing(db, job_id)

        logger.info(f"[APPROVE] Processing upload {upload_id}")
        upload = product_upload_repo.get_by_id(db, upload_id)
        if not upload:
            job_tracker_service.update_item_status(db, job_id, str(upload_id), "failed", "Upload not found")
            job_tracker_service.mark_job_failed(db, job_id, "Upload not found")
            return

        # Mark as approved
        upload.submission_status = "approved"
        upload.approval_status = "approved"
        upload.admin_id = admin_id
        upload.approved_at = datetime.utcnow()
        db.commit()

        # Start enrichment
        job_tracker_service.update_item_status(db, job_id, str(upload_id), "processing", "⏳ LLM normalization in progress...")
        from app.services.product_upload_enrichment import enrich_product_upload

        product = enrich_product_upload(db, upload_id, job_id=job_id)

        if product:
            logger.info(f"[APPROVE] Enrichment successful for {upload_id}, product_id={product.id}")
            upload.submission_status = "live"
            db.commit()
            job_tracker_service.update_item_status(db, job_id, str(upload_id), "completed", "✅ Enrichment complete & live!")
            job_tracker_service.mark_job_completed(db, job_id)
            logger.info(f"[APPROVE] Upload {upload_id} is now LIVE")
        else:
            error_msg = "Enrichment returned no product"
            logger.error(f"[APPROVE] {upload_id}: {error_msg}")
            job_tracker_service.update_item_status(db, job_id, str(upload_id), "failed", error_msg)
            job_tracker_service.mark_job_failed(db, job_id, error_msg)
    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[APPROVE ERROR] Failed to approve {upload_id}: {error_msg}", exc_info=True)
        job_tracker_service.update_item_status(db, job_id, str(upload_id), "failed", error_msg)
        job_tracker_service.mark_job_failed(db, job_id, error_msg)
    finally:
        db.close()


@router.post("/{upload_id}/approve")
def approve_upload(upload_id: uuid.UUID, req: schemas.ProductUploadApproveRequest,
                   admin: models.Admin = Depends(get_current_admin),
                   db: Session = Depends(get_db),
                   background_tasks: BackgroundTasks = BackgroundTasks()):
    """Approve a submission for enrichment + embedding + insertion.

    Returns job_id for SSE progress tracking.
    Enrichment happens in background.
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

        # Start background job
        background_tasks.add_task(_approve_background, job.id, upload_id, admin.id)

        logger.info(f"[APPROVE STARTED] Admin {admin.id} starting job {job.id} for upload {upload_id}")

        return ok(
            {"job_id": str(job.id)},
            f"✅ Approval started! Track progress via SSE."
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
    """Background job: approve and enrich multiple products sequentially with intelligent batching."""
    print(f"[BACKGROUND TASK] Starting job {job_id}", flush=True)
    logger.info(f"[BACKGROUND TASK] Starting job {job_id}")

    db = SessionLocal()
    logger.info(f"[BULK APPROVE] Job {job_id} started with {len(upload_ids)} uploads by admin {admin_id}")
    print(f"[BULK APPROVE] Job {job_id} started with {len(upload_ids)} uploads", flush=True)

    try:
        job_tracker_service.mark_job_processing(db, job_id)
        print(f"[BULK APPROVE] Marked job as processing", flush=True)

        # Fetch all uploads
        logger.info(f"[BULK APPROVE] Fetching {len(upload_ids)} uploads")
        uploads = [product_upload_repo.get_by_id(db, uid) for uid in upload_ids]
        uploads = [u for u in uploads if u]  # Filter out None values
        logger.info(f"[BULK APPROVE] Found {len(uploads)} uploads (some may have been not found)")

        # Split into intelligent batches
        batches = split_into_optimal_batches(uploads)
        logger.info(f"[BULK APPROVE] Split into {len(batches)} batches")

        for batch_idx, batch in enumerate(batches):
            logger.info(f"[BULK APPROVE] Processing batch {batch_idx + 1}/{len(batches)} with {len(batch)} products")

            for upload in batch:
                try:
                    logger.info(f"[BULK APPROVE] Processing upload {upload.id}: {upload.product_name} (status={upload.submission_status})")
                    job_tracker_service.update_item_status(
                        db, job_id, str(upload.id), "processing", "Enriching + embedding..."
                    )

                    # Check status before approval
                    if upload.submission_status not in ["under_review", "submitted_for_review"]:
                        error_msg = f"Cannot approve from {upload.submission_status} status"
                        logger.warning(f"[BULK APPROVE] {upload.id}: {error_msg}")
                        job_tracker_service.update_item_status(
                            db, job_id, str(upload.id), "failed", error_msg
                        )
                        continue

                    # Mark as approved
                    logger.info(f"[BULK APPROVE] Marking {upload.id} as approved")
                    upload.submission_status = "approved"
                    upload.approval_status = "approved"
                    upload.admin_id = admin_id
                    upload.approved_at = datetime.utcnow()
                    db.commit()
                    db.refresh(upload)

                    # Start enrichment
                    logger.info(f"[BULK APPROVE] Starting enrichment for {upload.id}")
                    from app.services.product_upload_enrichment import enrich_product_upload
                    product = enrich_product_upload(db, upload.id, job_id=job_id)

                    if product:
                        logger.info(f"[BULK APPROVE] Enrichment successful for {upload.id}, product_id={product.id}")

                        # Mark as live
                        upload.submission_status = "live"
                        db.commit()

                        job_tracker_service.update_item_status(
                            db, job_id, str(upload.id), "completed", "Enriched & live"
                        )
                        logger.info(f"[BULK APPROVE] Completed {upload.id}: {upload.product_name}")
                    else:
                        error_msg = "Enrichment returned no product"
                        logger.error(f"[BULK APPROVE] {upload.id}: {error_msg}")
                        job_tracker_service.update_item_status(
                            db, job_id, str(upload.id), "failed", error_msg
                        )
                except Exception as e:
                    error_msg = f"{type(e).__name__}: {str(e)}"
                    logger.error(f"[BULK APPROVE ERROR] Failed to approve {upload.id}: {error_msg}", exc_info=True)
                    job_tracker_service.update_item_status(
                        db, job_id, str(upload.id), "failed", error_msg
                    )

        job_tracker_service.mark_job_completed(db, job_id)
        logger.info(f"[BULK APPROVE DONE] Job {job_id} completed successfully")
    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[BULK APPROVE FATAL] Job {job_id} failed: {error_msg}", exc_info=True)
        job_tracker_service.mark_job_failed(db, job_id, error_msg)
    finally:
        db.close()


@router.post("/bulk-approve")
def bulk_approve_uploads(payload: dict, background_tasks: BackgroundTasks,
                        admin: models.Admin = Depends(get_current_admin),
                        db: Session = Depends(get_db)):
    """Bulk approve multiple products for enrichment + embedding sequentially.

    Uses intelligent batching to avoid token limit errors.
    Process happens in background with SSE tracking.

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
