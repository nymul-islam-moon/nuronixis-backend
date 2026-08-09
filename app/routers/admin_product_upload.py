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
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from app.database import get_db
from app.auth import get_current_admin
from app import models, schemas
from app.repositories import product_upload_repo
from app.api_response import ok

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


@router.post("/{upload_id}/approve")
def approve_upload(upload_id: uuid.UUID, req: schemas.ProductUploadApproveRequest,
                   admin: models.Admin = Depends(get_current_admin),
                   db: Session = Depends(get_db)):
    """Approve a submission for enrichment + embedding + insertion.

    Workflow:
    1. Normalize product (LLM: add synonyms, use cases, keywords)
    2. Generate embeddings (3 vectors: identity, semantic, full)
    3. Insert to Product table (product becomes searchable)
    4. Activate LLM for the page (if first product inserted)

    Status changes: under_review → approved → enriching → live
    """
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")

    if upload.submission_status not in ["under_review", "submitted_for_review"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                          detail=f"Cannot approve product in '{upload.submission_status}' status")

    # Mark as approved
    upload.submission_status = "approved"
    upload.approval_status = "approved"
    upload.admin_id = admin.id
    upload.admin_notes = req.admin_notes
    upload.approved_at = datetime.utcnow()
    db.commit()
    db.refresh(upload)

    # Start enrichment immediately
    from app.services.product_upload_enrichment import enrich_product_upload
    try:
        product = enrich_product_upload(db, upload_id)

        # After product insertion, activate LLM for the page
        if product:
            page = db.query(models.Page).filter(models.Page.id == upload.page_id).first()
            if page and not page.llm_enabled:
                page.llm_enabled = True
                db.commit()
                logger.info(f"LLM activated for page {page.id} after first product inserted")

            # Update upload status to live
            upload.submission_status = "live"
            db.commit()
            db.refresh(upload)

            return ok(
                schemas.ProductUploadResponse.model_validate(upload),
                f"✅ Approved & enriched! Product is live and searchable. LLM enabled for page."
            )
        else:
            logger.error(f"Enrichment returned None for upload {upload_id}")
            return ok(
                schemas.ProductUploadResponse.model_validate(upload),
                "⚠️ Approved but enrichment failed. Check logs."
            )
    except Exception as e:
        logger.error(f"Enrichment error for upload {upload_id}: {e}")
        upload.submission_status = "approved"  # Stay approved, enrichment can retry
        db.commit()
        return ok(
            schemas.ProductUploadResponse.model_validate(upload),
            f"⚠️ Approved but enrichment failed: {str(e)}"
        )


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
