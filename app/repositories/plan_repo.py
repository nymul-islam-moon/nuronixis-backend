import uuid
from typing import List, Optional
from sqlalchemy.orm import Session
from app import models


def get_by_id(db: Session, plan_id: uuid.UUID) -> Optional[models.Plan]:
    return db.query(models.Plan).filter(models.Plan.id == plan_id).first()


def get_by_code(db: Session, code: str) -> Optional[models.Plan]:
    return db.query(models.Plan).filter(models.Plan.code == code).first()


def list_active(db: Session) -> List[models.Plan]:
    return db.query(models.Plan).filter(models.Plan.is_active.is_(True)).order_by(models.Plan.id).all()


def list_all(db: Session) -> List[models.Plan]:
    return db.query(models.Plan).order_by(models.Plan.id).all()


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
