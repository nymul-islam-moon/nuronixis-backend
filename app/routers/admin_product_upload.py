"""Product upload review endpoints for admins.

Admin can:
- List uploads pending approval
- View upload details
- Approve (triggers enrichment + embedding)
- Reject (send feedback to page owner)
"""
import uuid
import logging
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from app.database import get_db
from app.auth import get_current_admin
from app import models, schemas
from app.repositories import product_upload_repo
from app.api_response import ok

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/product-uploads", tags=["admin-uploads"])


@router.get("/pending")
def list_pending_approvals(offset: int = 0, limit: int = 20, admin: models.Admin = Depends(get_current_admin),
                           db: Session = Depends(get_db)):
    """List product uploads waiting for admin approval."""
    uploads = product_upload_repo.get_pending_approval(db, offset, limit)
    return ok(
        [schemas.ProductUploadResponse.model_validate(u) for u in uploads],
        f"Found {len(uploads)} uploads pending approval."
    )


@router.get("/{upload_id}")
def get_upload_details(upload_id: uuid.UUID, admin: models.Admin = Depends(get_current_admin),
                       db: Session = Depends(get_db)):
    """View full details of an upload (data + validation errors)."""
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")

    return ok(
        schemas.ProductUploadResponse.model_validate(upload),
        "Upload details retrieved."
    )


@router.post("/{upload_id}/approve")
def approve_upload(upload_id: uuid.UUID, req: schemas.ProductUploadApproveRequest,
                   admin: models.Admin = Depends(get_current_admin),
                   db: Session = Depends(get_db)):
    """Approve an upload for enrichment + embedding.

    This triggers a background task to:
    1. Normalize (LLM: add synonyms, use cases, keywords in Bangla/English/Banglish)
    2. Embed (3 vectors: vec_identity, vec_semantic, vec_full)
    3. Create Product row → searchable in catalog
    """
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")
    if upload.approval_status != "pending":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                          detail=f"Upload is already {upload.approval_status}")

    # Mark as approved
    upload = product_upload_repo.approve(db, upload_id, admin.id, req.admin_notes)

    # Start enrichment immediately (sync - simpler than Celery for MVP)
    from app.services.product_upload_enrichment import enrich_product_upload
    try:
        product = enrich_product_upload(db, upload_id)
        if product:
            return ok(
                schemas.ProductUploadResponse.model_validate(upload),
                f"✅ Upload approved & enriched! Product {product.id} is now live."
            )
        else:
            return ok(
                schemas.ProductUploadResponse.model_validate(upload),
                "⚠️ Upload approved but enrichment failed. Check logs."
            )
    except Exception as e:
        logger.error(f"Enrichment error: {e}")
        return ok(
            schemas.ProductUploadResponse.model_validate(upload),
            f"❌ Enrichment error: {str(e)}"
        )


@router.post("/{upload_id}/reject")
def reject_upload(upload_id: uuid.UUID, req: schemas.ProductUploadRejectRequest,
                  admin: models.Admin = Depends(get_current_admin),
                  db: Session = Depends(get_db)):
    """Reject an upload with feedback (page owner can then resubmit with fixes)."""
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")
    if upload.approval_status != "pending":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                          detail=f"Upload is already {upload.approval_status}")

    upload = product_upload_repo.reject(db, upload_id, admin.id, req.rejection_reason)

    return ok(
        schemas.ProductUploadResponse.model_validate(upload),
        "Upload rejected. Page owner can fix and resubmit."
    )
