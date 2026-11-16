"""Attribute names the admin offers to every shop (see models.AttributeType)."""
import uuid

from sqlalchemy import func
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


def count_products_using(db: Session, key: str) -> int:
    """How many products have a value for this attribute (its key in their variant values).
    A product with several variants counts once."""
    from sqlalchemy import Text, cast  # noqa: PLC0415
    product = func.concat(cast(models.Product.page_id, Text), ":",
                          func.coalesce(models.Product.group_key, cast(models.Product.id, Text)))
    return (db.query(func.count(func.distinct(product)))
            .filter(models.Product.variant_attrs.has_key(key)).scalar() or 0)


def delete(db: Session, row: models.AttributeType) -> None:
    db.delete(row)
    db.commit()


def add(db: Session, row: models.AttributeType) -> models.AttributeType:
    db.add(row)
    db.commit()
    db.refresh(row)
    return row
