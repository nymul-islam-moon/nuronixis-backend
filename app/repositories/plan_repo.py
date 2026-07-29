import uuid
from typing import List, Optional, Tuple
from sqlalchemy import func
from sqlalchemy.orm import Session
from app import models


def get_by_id(db: Session, plan_id: uuid.UUID) -> Optional[models.Plan]:
    return db.query(models.Plan).filter(models.Plan.id == plan_id).first()


def list_active(db: Session) -> List[models.Plan]:
    return db.query(models.Plan).filter(models.Plan.is_active.is_(True)).order_by(models.Plan.created_at.desc()).all()


def list_all(db: Session) -> List[models.Plan]:
    return db.query(models.Plan).order_by(models.Plan.created_at.desc()).all()


def _search_query(db: Session, search: Optional[str], only_active: bool = False):
    q = db.query(models.Plan)
    if only_active:
        q = q.filter(models.Plan.is_active.is_(True))
    if search:
        pattern = f"%{search.strip()}%"
        q = q.filter(models.Plan.display_name.ilike(pattern))
    return q


def list_paginated(db: Session, offset: int, limit: int,
                   search: Optional[str] = None,
                   only_active: bool = False) -> List[models.Plan]:
    return (
        _search_query(db, search, only_active)
        .order_by(models.Plan.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )


def count_filtered(db: Session, search: Optional[str] = None,
                   only_active: bool = False) -> int:
    return _search_query(db, search, only_active).with_entities(func.count(models.Plan.id)).scalar()


def create(db: Session, plan: models.Plan) -> models.Plan:
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return plan


def update(db: Session, plan: models.Plan, changes: dict) -> models.Plan:
    for k, v in changes.items():
        if v is not None:
            setattr(plan, k, v)
    db.commit()
    db.refresh(plan)
    return plan


def deactivate(db: Session, plan: models.Plan) -> models.Plan:
    plan.is_active = False
    db.commit()
    db.refresh(plan)
    return plan


def subscription_count(db: Session, plan_id: uuid.UUID) -> int:
    return db.query(models.LLMSubscription).filter(models.LLMSubscription.plan_id == plan_id).count()


def delete(db: Session, plan: models.Plan) -> None:
    db.delete(plan)
    db.commit()
