"""Admin: attribute names (Size, Colour, ...) offered to every shop."""
import uuid
from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.modules.catalog.services import attribute_service

router = APIRouter(prefix="/api/admin/attributes", tags=["admin-attributes"])
_ADMIN = auth.get_current_admin


class AttributeIn(BaseModel):
    name: str
    sort_order: Optional[int] = None


class AttributeUpdate(BaseModel):
    name: Optional[str] = None
    sort_order: Optional[int] = None
    is_active: Optional[bool] = None


@router.get("", summary="All attribute names")
def list_attributes(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok({"items": attribute_service.list_for_admin(db)}, "Attributes retrieved.")


@router.post("", summary="Add an attribute name")
def create_attribute(data: AttributeIn, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(attribute_service.create(db, data.name, data.sort_order), "Attribute added.")


@router.delete("/{attribute_id}", summary="Delete an attribute name nobody uses")
def delete_attribute(attribute_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(attribute_service.delete(db, attribute_id), "Attribute deleted.")


@router.put("/{attribute_id}", summary="Rename, reorder, or switch an attribute on or off")
def update_attribute(attribute_id: uuid.UUID, data: AttributeUpdate,
                     admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(attribute_service.update(db, attribute_id, data.name, data.sort_order, data.is_active), "Attribute saved.")
