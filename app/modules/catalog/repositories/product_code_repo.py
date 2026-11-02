"""Short product codes of a Page (see models.ProductCode)."""
import uuid

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models

FIRST_CODE = 101


def get_for_group(db: Session, page_id: uuid.UUID, group_key: str) -> models.ProductCode | None:
    return (db.query(models.ProductCode)
            .filter(models.ProductCode.page_id == page_id, models.ProductCode.group_key == group_key).first())


def get_by_code(db: Session, page_id: uuid.UUID, code: int) -> models.ProductCode | None:
    return (db.query(models.ProductCode)
            .filter(models.ProductCode.page_id == page_id, models.ProductCode.code == code).first())


def codes_for_groups(db: Session, page_id: uuid.UUID, group_keys: list[str]) -> dict[str, int]:
    if not group_keys:
        return {}
    rows = (db.query(models.ProductCode.group_key, models.ProductCode.code)
            .filter(models.ProductCode.page_id == page_id, models.ProductCode.group_key.in_(group_keys)).all())
    return {k: c for k, c in rows}


def next_code(db: Session, page_id: uuid.UUID) -> int:
    top = db.query(func.max(models.ProductCode.code)).filter(models.ProductCode.page_id == page_id).scalar()
    return FIRST_CODE if top is None else top + 1


def add(db: Session, page_id: uuid.UUID, group_key: str, code: int) -> models.ProductCode:
    row = models.ProductCode(page_id=page_id, group_key=group_key, code=code)
    db.add(row)
    db.flush()
    return row
