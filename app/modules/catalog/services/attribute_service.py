"""Attribute names (Size, Colour, ...) the admin offers to every shop. Only the names live here;
each shop owner types the values on their own variants."""
import re
import uuid

from fastapi import status
from sqlalchemy.orm import Session

from app import models
from app.core.http_errors import bad_request
from app.modules.catalog.repositories import attribute_repo

MAX_NAME_CHARS = 60


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")[:40]


def serialize(a: models.AttributeType) -> dict:
    return {"id": str(a.id), "key": a.key, "name": a.name, "sort_order": a.sort_order, "is_active": bool(a.is_active)}


def list_for_admin(db: Session) -> list[dict]:
    return [serialize(a) for a in attribute_repo.list_all(db)]


def list_active(db: Session) -> list[models.AttributeType]:
    return attribute_repo.list_active(db)


def list_all_types(db: Session) -> list[models.AttributeType]:
    """Every attribute, switched on or off (the CSV import tells which columns are switched off)."""
    return attribute_repo.list_all(db)


def list_for_page(db: Session) -> list[dict]:
    return [serialize(a) for a in attribute_repo.list_active(db)]


def create(db: Session, name: str, sort_order: int | None = None) -> dict:
    name = (name or "").strip()
    if not name:
        raise bad_request("Enter the attribute name.")
    if len(name) > MAX_NAME_CHARS:
        raise bad_request(f"The attribute name can have at most {MAX_NAME_CHARS} characters.")
    key = slugify(name)
    if not key:
        raise bad_request("The attribute name needs letters or numbers.")
    if attribute_repo.get_by_key(db, key) is not None:
        raise bad_request("This attribute already exists.", status.HTTP_409_CONFLICT)
    if sort_order is None:
        sort_order = len(attribute_repo.list_all(db)) + 1
    return serialize(attribute_repo.add(db, models.AttributeType(key=key, name=name, sort_order=sort_order)))


def delete(db: Session, attribute_id: uuid.UUID) -> dict:
    """Remove an attribute name. Refused while products use it, so their values never lose their name;
    switching it off keeps those products working and stops shops from picking it for new variants."""
    a = attribute_repo.get(db, attribute_id)
    if a is None:
        raise bad_request("Attribute not found.", status.HTTP_404_NOT_FOUND)
    used = attribute_repo.count_products_using(db, a.key)
    if used:
        raise bad_request(
            f"{a.name} is used by {used} product{'s' if used != 1 else ''}, so it cannot be deleted. "
            "Switch it off instead: shops can then no longer pick it, and those products keep their values.",
            status.HTTP_409_CONFLICT)
    attribute_repo.delete(db, a)
    return {"id": str(attribute_id), "deleted": True}


def update(db: Session, attribute_id: uuid.UUID, name: str | None, sort_order: int | None, is_active: bool | None) -> dict:
    """The key never changes, so variants that already use it keep working."""
    a = attribute_repo.get(db, attribute_id)
    if a is None:
        raise bad_request("Attribute not found.", status.HTTP_404_NOT_FOUND)
    if name is not None:
        name = name.strip()
        if not name or len(name) > MAX_NAME_CHARS:
            raise bad_request(f"The attribute name must have 1 to {MAX_NAME_CHARS} characters.")
        a.name = name
    if sort_order is not None:
        a.sort_order = sort_order
    if is_active is not None:
        a.is_active = is_active
    db.commit()
    db.refresh(a)
    return serialize(a)
