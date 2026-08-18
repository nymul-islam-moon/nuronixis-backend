import uuid
from typing import Optional
from sqlalchemy import func
from sqlalchemy.orm import Session
from app import models


def get_by_id(db: Session, pack_id: uuid.UUID) -> Optional[models.BundlePack]:
    return db.query(models.BundlePack).filter(models.BundlePack.id == pack_id).first()


def get_by_code(db: Session, code: str) -> Optional[models.BundlePack]:
    return db.query(models.BundlePack).filter(models.BundlePack.code == code).first()


def _query(db: Session, search: Optional[str], only_active: bool):
    q = db.query(models.BundlePack)
    if only_active:
        q = q.filter(models.BundlePack.is_active.is_(True))
    if search:
        pattern = f"%{search.strip()}%"
        q = q.filter(models.BundlePack.name.ilike(pattern))
    return q


def list_paginated(db: Session, offset: int, limit: int,
                   search: Optional[str] = None, only_active: bool = False):
    return (_query(db, search, only_active)
            .order_by(models.BundlePack.sort_order.asc(), models.BundlePack.price_bdt.asc())
            .offset(offset).limit(limit).all())


def count_filtered(db: Session, search: Optional[str] = None, only_active: bool = False) -> int:
    return _query(db, search, only_active).with_entities(func.count(models.BundlePack.id)).scalar()


def create(db: Session, pack: models.BundlePack) -> models.BundlePack:
    db.add(pack); db.commit(); db.refresh(pack); return pack


def update(db: Session, pack: models.BundlePack, changes: dict) -> models.BundlePack:
    for k, v in changes.items():
        setattr(pack, k, v)
    db.commit(); db.refresh(pack); return pack


def delete(db: Session, pack: models.BundlePack) -> None:
    db.delete(pack); db.commit()
