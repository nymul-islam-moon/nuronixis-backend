import uuid
from typing import List, Optional
from sqlalchemy import func
from sqlalchemy.orm import Session
from app import models


def get_by_id(db: Session, tier_id: uuid.UUID) -> Optional[models.ServerAccessTier]:
    return db.query(models.ServerAccessTier).filter(models.ServerAccessTier.id == tier_id).first()


def get_by_code(db: Session, code: str) -> Optional[models.ServerAccessTier]:
    return db.query(models.ServerAccessTier).filter(models.ServerAccessTier.code == code).first()


def _query(db: Session, search: Optional[str], only_active: bool):
    q = db.query(models.ServerAccessTier)
    if only_active:
        q = q.filter(models.ServerAccessTier.is_active.is_(True))
    if search:
        pattern = f"%{search.strip()}%"
        q = q.filter(models.ServerAccessTier.display_name.ilike(pattern))
    return q


def list_paginated(db: Session, offset: int, limit: int,
                   search: Optional[str] = None, only_active: bool = False):
    return (_query(db, search, only_active)
            .order_by(models.ServerAccessTier.price_cents.asc())
            .offset(offset).limit(limit).all())


def count_filtered(db: Session, search: Optional[str] = None, only_active: bool = False) -> int:
    return _query(db, search, only_active).with_entities(func.count(models.ServerAccessTier.id)).scalar()


def create(db: Session, tier: models.ServerAccessTier) -> models.ServerAccessTier:
    db.add(tier); db.commit(); db.refresh(tier); return tier


def update(db: Session, tier: models.ServerAccessTier, changes: dict) -> models.ServerAccessTier:
    for k, v in changes.items():
        setattr(tier, k, v)
    db.commit(); db.refresh(tier); return tier


def delete(db: Session, tier: models.ServerAccessTier) -> None:
    db.delete(tier); db.commit()
