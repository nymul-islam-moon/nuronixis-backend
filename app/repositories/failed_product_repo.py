import uuid
from typing import List, Optional
from sqlalchemy import func
from sqlalchemy.orm import Session
from app import models


def create(db: Session, fp: models.FailedProduct) -> models.FailedProduct:
    db.add(fp); db.commit(); db.refresh(fp); return fp


def bulk_create(db: Session, rows: list[dict]) -> int:
    """Insert many failed_products rows in one commit. Returns count inserted."""
    if not rows:
        return 0
    db.bulk_save_objects([models.FailedProduct(**r) for r in rows])
    db.commit()
    return len(rows)


def get_by_id(db: Session, fp_id: uuid.UUID) -> Optional[models.FailedProduct]:
    return db.query(models.FailedProduct).filter(models.FailedProduct.id == fp_id).first()


def list_for_page(db: Session, page_id: uuid.UUID, offset: int, limit: int) -> List[models.FailedProduct]:
    return (db.query(models.FailedProduct)
            .filter(models.FailedProduct.page_id == page_id)
            .order_by(models.FailedProduct.created_at.desc())
            .offset(offset).limit(limit).all())


def count_for_page(db: Session, page_id: uuid.UUID) -> int:
    return (db.query(func.count(models.FailedProduct.id))
            .filter(models.FailedProduct.page_id == page_id).scalar())


def delete(db: Session, fp: models.FailedProduct) -> None:
    db.delete(fp); db.commit()


def delete_all_for_page(db: Session, page_id: uuid.UUID) -> int:
    n = (db.query(models.FailedProduct)
         .filter(models.FailedProduct.page_id == page_id).delete())
    db.commit()
    return n
