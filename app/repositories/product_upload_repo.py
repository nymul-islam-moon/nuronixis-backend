"""Repository for ProductUpload data access."""
import uuid
from sqlalchemy.orm import Session
from app import models


def create(db: Session, page_id: uuid.UUID, data: dict) -> models.ProductUpload:
    """Create a new product upload request."""
    upload = models.ProductUpload(
        page_id=page_id,
        product_name=data.get("product_name"),
        category=data.get("category"),
        description=data.get("description"),
        price=data.get("price"),
        discount_price=data.get("discount_price"),
        stock=data.get("stock"),
        post_link=data.get("post_link"),
        attributes=data.get("attributes", {}),
        is_valid=data.get("is_valid", False),
        validation_errors=data.get("validation_errors", [])
    )
    db.add(upload)
    db.commit()
    db.refresh(upload)
    return upload


def get_by_id(db: Session, upload_id: uuid.UUID) -> models.ProductUpload | None:
    """Get upload by ID."""
    return db.query(models.ProductUpload).filter(
        models.ProductUpload.id == upload_id
    ).first()


def get_by_page_id(db: Session, page_id: uuid.UUID, offset: int = 0, limit: int = 20) -> list[models.ProductUpload]:
    """Get uploads for a page — excludes live products (they appear in the product catalog instead)."""
    return db.query(models.ProductUpload).filter(
        models.ProductUpload.page_id == page_id,
        models.ProductUpload.submission_status != "live",
    ).order_by(models.ProductUpload.created_at.desc()).offset(offset).limit(limit).all()


def get_pending_approval(db: Session, offset: int = 0, limit: int = 20) -> list[models.ProductUpload]:
    """Get uploads pending admin approval."""
    return db.query(models.ProductUpload).filter(
        models.ProductUpload.approval_status == "pending"
    ).order_by(models.ProductUpload.created_at.asc()).offset(offset).limit(limit).all()


def update_validation(db: Session, upload_id: uuid.UUID, is_valid: bool, errors: list) -> models.ProductUpload:
    """Update validation status."""
    upload = get_by_id(db, upload_id)
    if upload:
        upload.is_valid = is_valid
        upload.validation_errors = errors
        db.commit()
        db.refresh(upload)
    return upload


def approve(db: Session, upload_id: uuid.UUID, admin_id: uuid.UUID) -> models.ProductUpload:
    """Mark upload as approved by admin."""
    upload = get_by_id(db, upload_id)
    if upload:
        upload.approval_status = "approved"
        upload.admin_id = admin_id
        upload.approved_at = __import__("datetime").datetime.utcnow()
        upload.enrichment_status = "pending"
        db.commit()
        db.refresh(upload)
    return upload


def reject(db: Session, upload_id: uuid.UUID, admin_id: uuid.UUID, reason: str) -> models.ProductUpload:
    """Mark upload as rejected by admin."""
    upload = get_by_id(db, upload_id)
    if upload:
        upload.approval_status = "rejected"
        upload.admin_id = admin_id
        upload.rejection_reason = reason
        db.commit()
        db.refresh(upload)
    return upload


def update_enrichment_status(db: Session, upload_id: uuid.UUID, status: str) -> models.ProductUpload:
    """Update enrichment processing status."""
    upload = get_by_id(db, upload_id)
    if upload:
        upload.enrichment_status = status
        db.commit()
        db.refresh(upload)
    return upload


def set_estimated_cost(db: Session, upload_id: uuid.UUID,
                       estimated_tokens: int, estimated_cost_usd: float,
                       estimated_cost_bdt: float) -> models.ProductUpload:
    """Set estimated cost (at submission time)."""
    upload = get_by_id(db, upload_id)
    if upload:
        upload.estimated_tokens = estimated_tokens
        upload.estimated_cost_usd = estimated_cost_usd
        upload.estimated_cost_bdt = estimated_cost_bdt
        db.commit()
        db.refresh(upload)
    return upload


def save_enrichment(db: Session, upload_id: uuid.UUID, enriched_metadata: dict,
                    vec_identity, vec_semantic, vec_full,
                    actual_tokens_input: int = 0, actual_tokens_output: int = 0,
                    actual_cost_usd: float = 0, actual_cost_bdt: float = 0) -> models.ProductUpload:
    """Save enrichment results (embeddings + metadata + actual costs)."""
    upload = get_by_id(db, upload_id)
    if upload:
        upload.enriched_metadata = enriched_metadata
        upload.vec_identity = vec_identity
        upload.vec_semantic = vec_semantic
        upload.vec_full = vec_full
        upload.enrichment_status = "done"

        # Save actual costs captured from API responses
        upload.actual_tokens_input = actual_tokens_input
        upload.actual_tokens_output = actual_tokens_output
        upload.actual_cost_usd = actual_cost_usd
        upload.actual_cost_bdt = actual_cost_bdt

        db.commit()
        db.refresh(upload)
    return upload


def delete(db: Session, upload_id: uuid.UUID) -> bool:
    """Delete (archive) an upload."""
    upload = get_by_id(db, upload_id)
    if upload:
        db.delete(upload)
        db.commit()
        return True
    return False
