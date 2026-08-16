"""Data access for merchant top-up requests (S6.M3)."""
import uuid
from typing import List, Optional, Tuple
from sqlalchemy.orm import Session
from app import models


def create(db: Session, req: models.TopUpRequest) -> models.TopUpRequest:
    db.add(req)
    db.commit()
    db.refresh(req)
    return req


def get_by_id(db: Session, req_id: uuid.UUID) -> Optional[models.TopUpRequest]:
    return db.query(models.TopUpRequest).filter(models.TopUpRequest.id == req_id).first()


def save(db: Session, req: models.TopUpRequest) -> models.TopUpRequest:
    db.commit()
    db.refresh(req)
    return req


def list_for_page(
    db: Session,
    page_id: uuid.UUID,
    offset: int,
    limit: int,
    status: Optional[str] = None,
) -> Tuple[List[models.TopUpRequest], int]:
    q = db.query(models.TopUpRequest).filter(models.TopUpRequest.page_id == page_id)
    if status:
        q = q.filter(models.TopUpRequest.status == status)
    total = q.count()
    items = (q.order_by(models.TopUpRequest.created_at.desc())
             .offset(offset).limit(limit).all())
    return items, total


def list_all(
    db: Session,
    offset: int,
    limit: int,
    status: Optional[str] = None,
    page_id: Optional[uuid.UUID] = None,
) -> Tuple[List[models.TopUpRequest], int]:
    q = db.query(models.TopUpRequest)
    if status:
        q = q.filter(models.TopUpRequest.status == status)
    if page_id:
        q = q.filter(models.TopUpRequest.page_id == page_id)
    total = q.count()
    items = (q.order_by(models.TopUpRequest.created_at.desc())
             .offset(offset).limit(limit).all())
    return items, total
