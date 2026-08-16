import uuid
from typing import List, Optional
from datetime import datetime
from decimal import Decimal
from sqlalchemy import func
from sqlalchemy.orm import Session
from app import models


def list_for_page(db: Session, page_id: uuid.UUID, offset: int, limit: int) -> List[models.CostLog]:
    return (db.query(models.CostLog)
            .filter(models.CostLog.page_id == page_id)
            .order_by(models.CostLog.created_at.desc())
            .offset(offset).limit(limit).all())


def count_for_page(db: Session, page_id: uuid.UUID) -> int:
    return (db.query(func.count(models.CostLog.id))
            .filter(models.CostLog.page_id == page_id).scalar())


def sum_for_page(db: Session, page_id: uuid.UUID) -> dict:
    """Return {'total_bdt': Decimal, 'total_usd': Decimal, 'op_count': int} for a page."""
    q = db.query(
        func.coalesce(func.sum(models.CostLog.cost_bdt), 0).label("total_bdt"),
        func.coalesce(func.sum(models.CostLog.cost_usd), 0).label("total_usd"),
        func.count(models.CostLog.id).label("op_count"),
    ).filter(models.CostLog.page_id == page_id)
    row = q.first()
    return {
        "total_bdt": float(row.total_bdt or 0),
        "total_usd": float(row.total_usd or 0),
        "op_count": int(row.op_count or 0),
    }
