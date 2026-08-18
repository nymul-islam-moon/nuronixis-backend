"""Repository for ProductUpload data access."""
import uuid
from datetime import datetime
from sqlalchemy.orm import Session
from app import models


def create(db: Session, page_id: uuid.UUID, data: dict) -> models.ProductUpload:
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


def get_active_by_name_for_page(
    db: Session,
    page_id: uuid.UUID,
    product_name: str,
    exclude_id: uuid.UUID | None = None,
) -> models.ProductUpload | None:
    """S7.M2 — case-insensitive lookup of an active (not soft-deleted) upload
    by product_name on a page. Used by the duplicate-detection prompt so a
    page owner adding a name that's already in draft / under_review sees it
    rather than silently creating a second row."""
    from sqlalchemy import func
    needle = (product_name or "").strip()
    if not needle:
        return None
    q = (
        db.query(models.ProductUpload)
        .filter(
            models.ProductUpload.page_id == page_id,
            models.ProductUpload.soft_deleted_at.is_(None),
            func.lower(models.ProductUpload.product_name) == needle.lower(),
        )
    )
    if exclude_id is not None:
        q = q.filter(models.ProductUpload.id != exclude_id)
    return q.order_by(models.ProductUpload.created_at.desc()).first()


def get_by_id(db: Session, upload_id: uuid.UUID) -> models.ProductUpload | None:
    return db.query(models.ProductUpload).filter(
        models.ProductUpload.id == upload_id
    ).first()


def get_by_page_id(db: Session, page_id: uuid.UUID, offset: int = 0, limit: int = 20) -> list[models.ProductUpload]:
    """Get uploads for a page — only active workflow items (not deleted).
    Approved+successful products are deleted from this table; they live in products table."""
    return db.query(models.ProductUpload).filter(
        models.ProductUpload.page_id == page_id,
        models.ProductUpload.soft_deleted_at.is_(None),
    ).order_by(models.ProductUpload.created_at.desc()).offset(offset).limit(limit).all()


def get_pending_approval(db: Session, offset: int = 0, limit: int = 20) -> list[models.ProductUpload]:
    return db.query(models.ProductUpload).filter(
        models.ProductUpload.approval_status == "pending"
    ).order_by(models.ProductUpload.created_at.asc()).offset(offset).limit(limit).all()


def count_inflight_for_page(
    db: Session, page_id: uuid.UUID, exclude_upload_id: uuid.UUID | None = None
) -> int:
    """S6 slot-cap accounting — count uploads that will become live products
    if enrichment succeeds. Covers submitted_for_review, under_review, and
    approved (enrichment queued or running). Excludes the current upload
    when a caller wants to know "would submitting this one exceed the cap"."""
    q = db.query(models.ProductUpload).filter(
        models.ProductUpload.page_id == page_id,
        models.ProductUpload.soft_deleted_at.is_(None),
        models.ProductUpload.submission_status.in_(
            ["submitted_for_review", "under_review", "approved"]
        ),
    )
    if exclude_upload_id is not None:
        q = q.filter(models.ProductUpload.id != exclude_upload_id)
    return q.count()


def list_awaiting_review(
    db: Session, offset: int = 0, limit: int = 20
) -> list[models.ProductUpload]:
    """List uploads in submitted_for_review or under_review status —
    what admin sees in the pending queue."""
    from sqlalchemy import and_
    return (
        db.query(models.ProductUpload)
        .filter(
            and_(
                models.ProductUpload.submission_status.in_(
                    ["submitted_for_review", "under_review"]
                ),
            )
        )
        .order_by(models.ProductUpload.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )


def update_validation(db: Session, upload_id: uuid.UUID, is_valid: bool, errors: list) -> models.ProductUpload:
    upload = get_by_id(db, upload_id)
    if upload:
        upload.is_valid = is_valid
        upload.validation_errors = errors
        db.commit()
        db.refresh(upload)
    return upload


def approve(db: Session, upload_id: uuid.UUID, admin_id: uuid.UUID) -> models.ProductUpload:
    upload = get_by_id(db, upload_id)
    if upload:
        upload.approval_status = "approved"
        upload.admin_id = admin_id
        upload.approved_at = datetime.utcnow()
        upload.enrichment_status = "pending"
        db.commit()
        db.refresh(upload)
    return upload


def reject(db: Session, upload_id: uuid.UUID, admin_id: uuid.UUID, reason: str) -> models.ProductUpload:
    upload = get_by_id(db, upload_id)
    if upload:
        upload.approval_status = "rejected"
        upload.submission_status = "rejected"
        upload.admin_id = admin_id
        upload.rejection_reason = reason
        upload.rejected_at = datetime.utcnow()
        db.commit()
        db.refresh(upload)
    return upload


def update_enrichment_status(db: Session, upload_id: uuid.UUID, status: str) -> models.ProductUpload:
    upload = get_by_id(db, upload_id)
    if upload:
        upload.enrichment_status = status
        db.commit()
        db.refresh(upload)
    return upload


def save_actual_costs(db: Session, upload_id: uuid.UUID,
                      actual_tokens_input: int = 0, actual_tokens_output: int = 0,
                      actual_cost_usd: float = 0, actual_cost_bdt: float = 0) -> models.ProductUpload:
    """Save actual API costs after enrichment completes. Called just before the row is deleted on success."""
    upload = get_by_id(db, upload_id)
    if upload:
        upload.actual_tokens_input = actual_tokens_input
        upload.actual_tokens_output = actual_tokens_output
        upload.actual_cost_usd = actual_cost_usd
        upload.actual_cost_bdt = actual_cost_bdt
        upload.enrichment_status = "done"
        db.commit()
        db.refresh(upload)
    return upload


def mark_processing_failed(db: Session, upload_id: uuid.UUID) -> models.ProductUpload:
    """Mark upload as processing_failed — page owner sees this in their submissions list."""
    upload = get_by_id(db, upload_id)
    if upload:
        upload.submission_status = "processing_failed"
        upload.enrichment_status = "failed"
        db.commit()
        db.refresh(upload)
    return upload


def set_estimated_cost(db: Session, upload_id: uuid.UUID,
                       estimated_tokens: int, estimated_cost_usd: float,
                       estimated_cost_bdt: float) -> models.ProductUpload:
    upload = get_by_id(db, upload_id)
    if upload:
        upload.estimated_tokens = estimated_tokens
        upload.estimated_cost_usd = estimated_cost_usd
        upload.estimated_cost_bdt = estimated_cost_bdt
        db.commit()
        db.refresh(upload)
    return upload


def delete(db: Session, upload_id: uuid.UUID) -> bool:
    """Hard-delete an upload row. Called after successful enrichment or by page owner."""
    upload = get_by_id(db, upload_id)
    if upload:
        db.delete(upload)
        db.commit()
        return True
    return False
