import uuid
import logging
from typing import List, Optional
from datetime import datetime
from sqlalchemy import func
from sqlalchemy.orm import Session
from app import models
from app.constants import FailedProductErrorType

logger = logging.getLogger(__name__)


def create(
    db: Session,
    page_id: uuid.UUID,
    upload_id: uuid.UUID,
    product_name: str,
    category: str,
    stage: str,
    reason: str,
    error_type: str = "transient",
    error_details: dict = None,
    upload_job_id: uuid.UUID = None,
    raw_row: dict = None,
) -> models.FailedProduct:
    """Create a detailed failed product record."""
    fp = models.FailedProduct(
        page_id=page_id,
        upload_id=upload_id,
        upload_job_id=upload_job_id,
        product_name=product_name,
        category=category,
        stage=stage,
        reason=reason,
        error_type=error_type,
        error_details=error_details or {},
        raw_row=raw_row or {},
        retry_count=0,
        can_retry=error_type == FailedProductErrorType.TRANSIENT,
    )
    db.add(fp)
    db.commit()
    db.refresh(fp)

    # The upload spent a product slot; the product failed on our side, so the
    # merchant gets that slot back (system fault, not their mistake).
    from app.modules.billing.repositories import page_account_repo
    page_account_repo.refund_product_slot(db, page_id, ref_id=fp.id)

    logger.info(f"[FAILED_PRODUCT] {product_name}: {stage}/{error_type} - {reason}")
    return fp


def bulk_create(db: Session, rows: list[dict]) -> int:
    """Insert many failed_products rows in one commit. Returns count inserted."""
    if not rows:
        return 0
    db.bulk_save_objects([models.FailedProduct(**r) for r in rows])
    db.commit()
    return len(rows)


def get_by_id(db: Session, fp_id: uuid.UUID, include_deleted: bool = False) -> Optional[models.FailedProduct]:
    """Get failed product by ID."""
    query = db.query(models.FailedProduct).filter(models.FailedProduct.id == fp_id)
    if not include_deleted:
        query = query.filter(models.FailedProduct.soft_deleted_at.is_(None))
    return query.first()


def list_for_page(
    db: Session,
    page_id: uuid.UUID,
    offset: int = 0,
    limit: int = 20,
    can_retry: Optional[bool] = None
) -> List[models.FailedProduct]:
    """Get failed products for a page (excludes soft-deleted)."""
    query = db.query(models.FailedProduct).filter(
        models.FailedProduct.page_id == page_id,
        models.FailedProduct.soft_deleted_at.is_(None),
    )
    if can_retry is not None:
        query = query.filter(models.FailedProduct.can_retry == can_retry)
    return query.order_by(models.FailedProduct.created_at.desc()).offset(offset).limit(limit).all()


def count_for_page(db: Session, page_id: uuid.UUID) -> int:
    """Count active failed products for a page."""
    return (db.query(func.count(models.FailedProduct.id))
            .filter(models.FailedProduct.page_id == page_id,
                    models.FailedProduct.soft_deleted_at.is_(None))
            .scalar())


def get_retryable(db: Session, page_id: uuid.UUID) -> List[models.FailedProduct]:
    """Get all retryable failed products for a page."""
    return db.query(models.FailedProduct).filter(
        models.FailedProduct.page_id == page_id,
        models.FailedProduct.can_retry.is_(True),
        models.FailedProduct.soft_deleted_at.is_(None),
    ).all()


def increment_retry_count(db: Session, fp_id: uuid.UUID) -> Optional[models.FailedProduct]:
    """Increment retry count and update last retry time."""
    fp = get_by_id(db, fp_id)
    if fp:
        fp.retry_count += 1
        fp.last_retry_at = datetime.utcnow()
        db.commit()
        db.refresh(fp)
    return fp


def set_can_retry(db: Session, fp_id: uuid.UUID, can_retry: bool) -> Optional[models.FailedProduct]:
    """Set retry capability flag."""
    fp = get_by_id(db, fp_id)
    if fp:
        fp.can_retry = can_retry
        db.commit()
        db.refresh(fp)
    return fp


def soft_delete(db: Session, fp_id: uuid.UUID) -> bool:
    """Soft-delete a failed product."""
    fp = get_by_id(db, fp_id)
    if fp:
        fp.soft_deleted_at = datetime.utcnow()
        db.commit()
        return True
    return False


def soft_delete_old_records(db: Session, days_old: int = 90) -> int:
    """Soft-delete failed products older than N days (admin maintenance)."""
    cutoff_timestamp = (datetime.utcnow().timestamp() - (days_old * 86400))
    count = db.query(models.FailedProduct).filter(
        models.FailedProduct.created_at.timestamp() < cutoff_timestamp,
        models.FailedProduct.soft_deleted_at.is_(None),
    ).update({"soft_deleted_at": datetime.utcnow()})
    db.commit()
    logger.info(f"[MAINTENANCE] Soft-deleted {count} failed products older than {days_old} days")
    return count


def delete(db: Session, fp: models.FailedProduct) -> None:
    """Hard-delete a failed product (use with caution)."""
    db.delete(fp)
    db.commit()


def delete_all_for_page(db: Session, page_id: uuid.UUID) -> int:
    """Hard-delete all failed products for a page (use with caution)."""
    n = (db.query(models.FailedProduct)
         .filter(models.FailedProduct.page_id == page_id)
         .delete())
    db.commit()
    logger.warning(f"[DANGEROUS] Hard-deleted {n} failed products for page {page_id}")
    return n
