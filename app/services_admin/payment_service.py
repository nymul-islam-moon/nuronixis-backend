"""Thin payment lookups. Payment CREATION is on subscription_service.record_payment()
so that recording a payment against a subscription can also emit an audit entry."""
import uuid
from typing import List
from sqlalchemy.orm import Session
from app import models
from app.repositories import payment_repo


def list_for_subscription(db: Session, subscription_id: uuid.UUID) -> List[models.Payment]:
    return payment_repo.list_by_subscription(db, subscription_id)
