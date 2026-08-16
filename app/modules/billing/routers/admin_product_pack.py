"""Admin CRUD for the Product Packs catalog (SKU 2, blueprint section 6 (Product Pack))."""
import uuid
from typing import Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.schemas_admin import ProductPackCreate, ProductPackUpdate, ProductPackOut
from app.modules.billing.services import product_pack_service
from app.core.api_response import ApiResponse, ok, paginated
from app.shared.system_log import system_log

router = APIRouter(prefix="/api/admin/product-packs", tags=["admin:product-packs"])
_ADMIN = auth.get_current_admin


@router.get("", response_model=ApiResponse)
def list_packs(
    offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=200),
    search: Optional[str] = Query(None),
    only_active: bool = Query(False),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    packs, total = product_pack_service.list_packs_paginated(db, offset, limit, search, only_active)
    items = [ProductPackOut.model_validate(p).model_dump() for p in packs]
    return paginated(items, total, offset, limit, "Product packs retrieved.")


@router.post("", response_model=ApiResponse[ProductPackOut])
def create_pack(data: ProductPackCreate,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    pack = product_pack_service.create_pack(db, data)
    system_log("product_pack_created", pack_id=str(pack.id), code=pack.code,
               product_slots=pack.product_slots, price_cents=pack.price_cents, by_admin=admin.email)
    return ok(ProductPackOut.model_validate(pack), "Product pack created.")


@router.get("/{pack_id}", response_model=ApiResponse[ProductPackOut])
def get_pack(pack_id: uuid.UUID,
             admin: models.Admin = Depends(_ADMIN),
             db: Session = Depends(get_db)):
    pack = product_pack_service.get_pack(db, pack_id)
    return ok(ProductPackOut.model_validate(pack), "Product pack retrieved.")


@router.patch("/{pack_id}", response_model=ApiResponse[ProductPackOut])
def update_pack(pack_id: uuid.UUID, data: ProductPackUpdate,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    pack = product_pack_service.update_pack(db, pack_id, data)
    return ok(ProductPackOut.model_validate(pack), "Product pack updated.")


@router.delete("/{pack_id}", response_model=ApiResponse)
def delete_pack(pack_id: uuid.UUID,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    product_pack_service.delete_pack(db, pack_id)
    return ok(None, "Product pack deleted.")
