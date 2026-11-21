"""Short product codes of a Page (see models.ProductCode)."""
import uuid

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
    """The next free code. A code never starts with another product's code (and is never the start of one), so an
    option code (the product code with the option number after it: P101 -> P1011) can only mean one product."""
    taken = {str(c) for (c,) in db.query(models.ProductCode.code).filter(models.ProductCode.page_id == page_id)}
    code = FIRST_CODE if not taken else max(int(c) for c in taken) + 1
    while any(str(code).startswith(t) or t.startswith(str(code)) for t in taken):
        code += 1
    return code


def get_codes_for_groups(db: Session, page_id: uuid.UUID, group_keys: list[str]) -> dict[str, models.ProductCode]:
    if not group_keys:
        return {}
    rows = (db.query(models.ProductCode)
            .filter(models.ProductCode.page_id == page_id, models.ProductCode.group_key.in_(group_keys)).all())
    return {r.group_key: r for r in rows}


def add(db: Session, page_id: uuid.UUID, group_key: str, code: int) -> models.ProductCode:
    row = models.ProductCode(page_id=page_id, group_key=group_key, code=code)
    db.add(row)
    db.flush()
    return row
