from datetime import datetime
from typing import List, Optional
from sqlalchemy import func
from sqlalchemy.orm import Session
from app import models


def list_by_subscription(db: Session, subscription_id: int) -> List[models.Payment]:
    return (
        db.query(models.Payment)
        .filter(models.Payment.subscription_id == subscription_id)
        .order_by(models.Payment.received_at.desc())
        .all()
    )


def sum_by_subscription_since(db: Session, subscription_id: int, since_dt: Optional[datetime]) -> int:
    q = db.query(func.coalesce(func.sum(models.Payment.amount_cents), 0)).filter(
        models.Payment.subscription_id == subscription_id
    )
    if since_dt is not None:
        q = q.filter(models.Payment.received_at >= since_dt)
    return int(q.scalar() or 0)


def create(db: Session, payment: models.Payment) -> models.Payment:
    db.add(payment)
    db.commit()
    db.refresh(payment)
    return payment
