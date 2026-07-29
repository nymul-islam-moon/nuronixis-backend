import uuid
from typing import List, Optional
from sqlalchemy import func
from sqlalchemy.orm import Session
from app import models


def get_by_id(db: Session, customer_id: uuid.UUID) -> Optional[models.Customer]:
    return db.query(models.Customer).filter(models.Customer.id == customer_id).first()


def get_by_email(db: Session, email: str) -> Optional[models.Customer]:
    return db.query(models.Customer).filter(models.Customer.email == email).first()


def list_all(db: Session) -> List[models.Customer]:
    return db.query(models.Customer).order_by(models.Customer.created_at.desc()).all()


def _search_query(db: Session, search: Optional[str]):
    q = db.query(models.Customer)
    if search:
        pattern = f"%{search.strip()}%"
        q = q.filter(
            models.Customer.name.ilike(pattern) |
            models.Customer.email.ilike(pattern) |
            models.Customer.phone.ilike(pattern)
        )
    return q


def list_paginated(db: Session, offset: int, limit: int,
                   search: Optional[str] = None) -> List[models.Customer]:
    return (
        _search_query(db, search)
        .order_by(models.Customer.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )


def count_filtered(db: Session, search: Optional[str] = None) -> int:
    return _search_query(db, search).with_entities(func.count(models.Customer.id)).scalar()


def count_stats(db: Session) -> dict:
    total  = db.query(func.count(models.Customer.id)).scalar()
    active = db.query(func.count(models.Customer.id)).filter(models.Customer.is_active == True).scalar()
    return {"total": total, "active": active, "inactive": total - active}


def create(db: Session, customer: models.Customer) -> models.Customer:
    db.add(customer)
    db.commit()
    db.refresh(customer)
    return customer


def update(db: Session, customer: models.Customer, changes: dict) -> models.Customer:
    for key, value in changes.items():
        setattr(customer, key, value)
    db.commit()
    db.refresh(customer)
    return customer


def delete(db: Session, customer: models.Customer) -> None:
    db.delete(customer)
    db.commit()
