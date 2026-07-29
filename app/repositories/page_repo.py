import uuid
from typing import List, Optional
from sqlalchemy.orm import Session
from app import models


def get_by_id(db: Session, page_id: uuid.UUID) -> Optional[models.Page]:
    return db.query(models.Page).filter(models.Page.id == page_id).first()


def list_by_customer(db: Session, customer_id: uuid.UUID) -> List[models.Page]:
    return db.query(models.Page).filter(models.Page.customer_id == customer_id).all()


def list_all(db: Session) -> List[models.Page]:
    return db.query(models.Page).order_by(models.Page.created_at.desc()).all()


def create(db: Session, page: models.Page) -> models.Page:
    db.add(page)
    db.commit()
    db.refresh(page)
    return page


def delete_by_customer(db: Session, customer_id: uuid.UUID) -> int:
    n = db.query(models.Page).filter(models.Page.customer_id == customer_id).delete()
    db.commit()
    return n


def get_by_username(db: Session, page_username: str) -> Optional[models.Page]:
    return db.query(models.Page).filter(models.Page.page_username == page_username).first()


def update_meta(db: Session, page: models.Page, changes: dict) -> models.Page:
    for k, v in changes.items():
        setattr(page, k, v)
    db.commit()
    db.refresh(page)
    return page
