"""Admin CRUD for BundlePack — the unified subscription SKU (S6.M6, Appendix F)."""
import uuid
from typing import Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.schemas_admin import BundlePackCreate, BundlePackUpdate, BundlePackOut
from app.modules.billing.services import bundle_pack_service
from app.core.api_response import ApiResponse, ok, paginated
from app.shared.system_log import system_log

router = APIRouter(prefix="/api/admin/bundle-packs", tags=["admin:bundle-packs"])
_ADMIN = auth.get_current_admin


@router.get("", response_model=ApiResponse)
def list_packs(
    offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=200),
    search: Optional[str] = Query(None),
    only_active: bool = Query(False),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    packs, total = bundle_pack_service.list_packs_paginated(db, offset, limit, search, only_active)
    items = [BundlePackOut.model_validate(p).model_dump() for p in packs]
    return paginated(items, total, offset, limit, "Bundle packs retrieved.")


@router.post("", response_model=ApiResponse[BundlePackOut])
def create_pack(data: BundlePackCreate,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    pack = bundle_pack_service.create_pack(db, data)
    system_log("bundle_pack_created", pack_id=str(pack.id), code=pack.code,
               price_bdt=pack.price_bdt, duration_days=pack.duration_days,
               base_messages=pack.base_messages, max_products=pack.max_products,
               by_admin=admin.email)
    return ok(BundlePackOut.model_validate(pack), "Bundle pack created.")


@router.get("/{pack_id}", response_model=ApiResponse[BundlePackOut])
def get_pack(pack_id: uuid.UUID,
             admin: models.Admin = Depends(_ADMIN),
             db: Session = Depends(get_db)):
    pack = bundle_pack_service.get_pack(db, pack_id)
    return ok(BundlePackOut.model_validate(pack), "Bundle pack retrieved.")


@router.patch("/{pack_id}", response_model=ApiResponse[BundlePackOut])
def update_pack(pack_id: uuid.UUID, data: BundlePackUpdate,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    pack = bundle_pack_service.update_pack(db, pack_id, data)
    system_log("bundle_pack_updated", pack_id=str(pack.id), code=pack.code,
               changes=list(data.model_dump(exclude_unset=True).keys()),
               by_admin=admin.email)
    return ok(BundlePackOut.model_validate(pack), "Bundle pack updated.")


@router.delete("/{pack_id}", response_model=ApiResponse)
def delete_pack(pack_id: uuid.UUID,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    pack = bundle_pack_service.get_pack(db, pack_id)
    bundle_pack_service.delete_pack(db, pack_id)
    system_log("bundle_pack_deleted", pack_id=str(pack_id), code=pack.code, by_admin=admin.email)
    return ok(None, "Bundle pack deleted.")
