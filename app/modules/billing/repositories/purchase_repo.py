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


PURCHASE_SORTS = {"created_at": models.Purchase.created_at, "amount": models.Purchase.amount_paid_cents}


def list_page_rows(db: Session, page_id: uuid.UUID, params):
    """(one page of purchases, total): search payment reference, note, method and SKU type;
    sort created_at (default, newest first) or amount."""
    from sqlalchemy import String, cast  # noqa: PLC0415
    from app.core.list_query import paginate, search, sorted_by  # noqa: PLC0415
    P = models.Purchase
    q = db.query(P).filter(P.page_id == page_id)
    q = search(q, params.q, P.payment_ref, P.payment_note, cast(P.payment_method, String), P.sku_type)
    q = sorted_by(q, params, PURCHASE_SORTS, default="created_at", tiebreak=P.id)
    return paginate(q, params)


def count_for_page(db: Session, page_id: uuid.UUID) -> int:
    return (db.query(func.count(models.Purchase.id))
            .filter(models.Purchase.page_id == page_id).scalar())
