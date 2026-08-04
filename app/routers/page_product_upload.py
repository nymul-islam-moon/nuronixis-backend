"""Product upload endpoints for page owners (page login).

Page owners can:
- Submit product data for validation
- View their uploads and validation status
- Delete/archive uploads
"""
import uuid
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from app.database import get_db
from app.auth import get_current_page
from app import models, schemas
from app.repositories import product_upload_repo
from app.services_admin.product_upload_validation import validate_product_upload
from app.api_response import ok

router = APIRouter(prefix="/page/uploads", tags=["page-uploads"])


@router.post("")
def submit_product(data: schemas.ProductUploadCreate, page: models.Page = Depends(get_current_page),
                   db: Session = Depends(get_db)):
    """Submit a product for upload. Data is validated immediately.

    Sparse data is OK! LLM will enrich it after admin approves.
    """
    # Validate
    is_valid, errors = validate_product_upload(data.model_dump())

    # Store upload request
    upload = product_upload_repo.create(db, page.id, {
        **data.model_dump(),
        "is_valid": is_valid,
        "validation_errors": errors
    })

    return ok(
        schemas.ProductUploadResponse.model_validate(upload),
        "Product submitted for validation."
    )


@router.get("")
def list_uploads(offset: int = 0, limit: int = 20, page: models.Page = Depends(get_current_page),
                 db: Session = Depends(get_db)):
    """List your product uploads with validation status."""
    uploads = product_upload_repo.get_by_page_id(db, page.id, offset, limit)
    return ok(
        [schemas.ProductUploadResponse.model_validate(u) for u in uploads],
        f"Found {len(uploads)} uploads."
    )


@router.get("/{upload_id}")
def get_upload(upload_id: uuid.UUID, page: models.Page = Depends(get_current_page),
               db: Session = Depends(get_db)):
    """Get details of an upload (including validation errors if any)."""
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")
    if upload.page_id != page.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your upload")

    return ok(
        schemas.ProductUploadResponse.model_validate(upload),
        "Upload details retrieved."
    )


@router.delete("/{upload_id}")
def delete_upload(upload_id: uuid.UUID, page: models.Page = Depends(get_current_page),
                  db: Session = Depends(get_db)):
    """Delete/archive an upload (only allowed if not already approved/enriched)."""
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")
    if upload.page_id != page.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your upload")
    if upload.approval_status == "approved":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                          detail="Cannot delete approved uploads")

    product_upload_repo.delete(db, upload_id)
    return ok(None, "Upload deleted.")
