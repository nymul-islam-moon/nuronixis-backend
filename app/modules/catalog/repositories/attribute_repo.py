"""Attribute names the admin offers to every shop (see models.AttributeType)."""
import uuid

from sqlalchemy.orm import Session

from app import models


def list_all(db: Session) -> list[models.AttributeType]:
    return db.query(models.AttributeType).order_by(models.AttributeType.sort_order, models.AttributeType.name).all()


def list_active(db: Session) -> list[models.AttributeType]:
    return (db.query(models.AttributeType).filter(models.AttributeType.is_active.is_(True))
            .order_by(models.AttributeType.sort_order, models.AttributeType.name).all())


def get(db: Session, attribute_id: uuid.UUID) -> models.AttributeType | None:
    return db.get(models.AttributeType, attribute_id)


def get_by_key(db: Session, key: str) -> models.AttributeType | None:
    return db.query(models.AttributeType).filter(models.AttributeType.key == key).first()


def add(db: Session, row: models.AttributeType) -> models.AttributeType:
    db.add(row)
    db.commit()
    db.refresh(row)
    return row
