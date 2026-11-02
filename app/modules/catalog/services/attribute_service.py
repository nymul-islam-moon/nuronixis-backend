"""Attribute names (Size, Colour, ...) the admin offers to every shop. Only the names live here;
each shop owner types the values on their own variants."""
import re
import uuid

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.modules.catalog.repositories import attribute_repo

MAX_NAME_CHARS = 60


def _bad(detail: str, code: int = status.HTTP_400_BAD_REQUEST) -> HTTPException:
    return HTTPException(status_code=code, detail=detail)


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")[:40]


def serialize(a: models.AttributeType) -> dict:
    return {"id": str(a.id), "key": a.key, "name": a.name, "sort_order": a.sort_order, "is_active": bool(a.is_active)}


def list_for_admin(db: Session) -> list[dict]:
    return [serialize(a) for a in attribute_repo.list_all(db)]


def list_active(db: Session) -> list[models.AttributeType]:
    return attribute_repo.list_active(db)


def list_for_page(db: Session) -> list[dict]:
    return [serialize(a) for a in attribute_repo.list_active(db)]


def create(db: Session, name: str, sort_order: int | None = None) -> dict:
    name = (name or "").strip()
    if not name:
        raise _bad("Enter the attribute name.")
    if len(name) > MAX_NAME_CHARS:
        raise _bad(f"The attribute name can have at most {MAX_NAME_CHARS} characters.")
    key = slugify(name)
    if not key:
        raise _bad("The attribute name needs letters or numbers.")
    if attribute_repo.get_by_key(db, key) is not None:
        raise _bad("This attribute already exists.", status.HTTP_409_CONFLICT)
    if sort_order is None:
        sort_order = len(attribute_repo.list_all(db)) + 1
    return serialize(attribute_repo.add(db, models.AttributeType(key=key, name=name, sort_order=sort_order)))


def update(db: Session, attribute_id: uuid.UUID, name: str | None, sort_order: int | None, is_active: bool | None) -> dict:
    """The key never changes, so variants that already use it keep working."""
    a = attribute_repo.get(db, attribute_id)
    if a is None:
        raise _bad("Attribute not found.", status.HTTP_404_NOT_FOUND)
    if name is not None:
        name = name.strip()
        if not name or len(name) > MAX_NAME_CHARS:
            raise _bad(f"The attribute name must have 1 to {MAX_NAME_CHARS} characters.")
        a.name = name
    if sort_order is not None:
        a.sort_order = sort_order
    if is_active is not None:
        a.is_active = is_active
    db.commit()
    db.refresh(a)
    return serialize(a)
