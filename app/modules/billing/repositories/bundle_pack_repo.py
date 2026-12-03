import uuid
from typing import Optional
from sqlalchemy import func, or_
from sqlalchemy.orm import Session
from app import models


def get_by_id(db: Session, pack_id: uuid.UUID) -> Optional[models.BundlePack]:
    return db.query(models.BundlePack).filter(models.BundlePack.id == pack_id).first()


def get_by_code(db: Session, code: str) -> Optional[models.BundlePack]:
    return db.query(models.BundlePack).filter(models.BundlePack.code == code).first()


def _query(db: Session, search: Optional[str], only_active: bool, only_public: bool = False):
    q = db.query(models.BundlePack)
    if only_active or only_public:
        q = q.filter(models.BundlePack.is_active.is_(True))
    if only_public:
        q = q.filter(models.BundlePack.show_on_home.is_(True))
    if search:
        pattern = f"%{search.strip()}%"
        q = q.filter(models.BundlePack.name.ilike(pattern))
    return q


PACK_SORTS = {
    "sort_order": (models.BundlePack.sort_order, models.BundlePack.price_bdt),
    "created_at": (models.BundlePack.created_at,),
    "price": (models.BundlePack.price_bdt,),
    "name": (func.lower(models.BundlePack.name),),
}


def _filtered(db: Session, search, only_active, only_public, active):
    q = _query(db, search, only_active, only_public)
    if active is not None:
        q = q.filter(models.BundlePack.is_active.is_(active))
    return q


def list_paginated(db: Session, offset: int, limit: int,
                   search: Optional[str] = None, only_active: bool = False,
                   only_public: bool = False, sort: str = "sort_order", order: str = "asc",
                   active: Optional[bool] = None):
    cols = PACK_SORTS.get(sort, PACK_SORTS["sort_order"])
    ordered = [c.desc() if order == "desc" else c.asc() for c in cols] + [models.BundlePack.id]
    return (_filtered(db, search, only_active, only_public, active)
            .order_by(*ordered).offset(offset).limit(limit).all())


def list_for_page(db: Session, days_with_us: int) -> list:
    """Active plans the shop owner may see: shown to owners, and the Page has been with us long enough."""
    P = models.BundlePack
    return (db.query(P).filter(P.is_active.is_(True), P.show_on_home.is_(True),
                               or_(P.min_days_with_us.is_(None), P.min_days_with_us <= days_with_us))
            .order_by(P.sort_order.asc(), P.price_bdt.asc()).all())


def count_filtered(db: Session, search: Optional[str] = None, only_active: bool = False,
                   only_public: bool = False, active: Optional[bool] = None) -> int:
    return _filtered(db, search, only_active, only_public, active).with_entities(func.count(models.BundlePack.id)).scalar()


def active_counts(db: Session) -> dict:
    """{"total", "active", "inactive"} over every pack, for the stat cards."""
    total = db.query(func.count(models.BundlePack.id)).scalar() or 0
    active = db.query(func.count(models.BundlePack.id)).filter(models.BundlePack.is_active.is_(True)).scalar() or 0
    return {"total": total, "active": active, "inactive": total - active}


def create(db: Session, pack: models.BundlePack) -> models.BundlePack:
    db.add(pack)
    db.commit()
    db.refresh(pack)
    return pack


def update(db: Session, pack: models.BundlePack, changes: dict) -> models.BundlePack:
    for k, v in changes.items():
        setattr(pack, k, v)
    db.commit()
    db.refresh(pack)
    return pack


def delete(db: Session, pack: models.BundlePack) -> None:
    db.delete(pack)
    db.commit()
