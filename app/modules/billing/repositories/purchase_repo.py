import uuid
from typing import List, Optional
from sqlalchemy import func
from sqlalchemy.orm import Session
from app import models


def get_for_page(db: Session, page_id: uuid.UUID,
                 purchase_id: uuid.UUID) -> Optional[models.Purchase]:
    return (db.query(models.Purchase)
            .filter(models.Purchase.id == purchase_id,
                    models.Purchase.page_id == page_id)
            .first())


def create(db: Session, purchase: models.Purchase) -> models.Purchase:
    db.add(purchase)
    db.commit()
    db.refresh(purchase)
    return purchase


def list_for_page(db: Session, page_id: uuid.UUID, offset: int, limit: int) -> List[models.Purchase]:
    return (db.query(models.Purchase)
            .filter(models.Purchase.page_id == page_id)
            .order_by(models.Purchase.created_at.desc())
            .offset(offset).limit(limit).all())


def count_for_page(db: Session, page_id: uuid.UUID) -> int:
    return (db.query(func.count(models.Purchase.id))
            .filter(models.Purchase.page_id == page_id).scalar())
