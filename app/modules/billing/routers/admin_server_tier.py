"""Admin CRUD for the Server Access Tiers catalog (SKU 1, blueprint section 6 (Server Access tier))."""
import uuid
from typing import Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.schemas_admin import ServerTierCreate, ServerTierUpdate, ServerTierOut
from app.modules.billing.services import server_tier_service
from app.core.api_response import ApiResponse, ok, paginated
from app.shared.system_log import system_log

router = APIRouter(prefix="/api/admin/server-access-tiers", tags=["admin:server-access-tiers"])
_ADMIN = auth.get_current_admin


@router.get("", response_model=ApiResponse)
def list_tiers(
    offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=200),
    search: Optional[str] = Query(None),
    only_active: bool = Query(False),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    tiers, total = server_tier_service.list_tiers_paginated(db, offset, limit, search, only_active)
    items = [ServerTierOut.model_validate(t).model_dump() for t in tiers]
    return paginated(items, total, offset, limit, "Server access tiers retrieved.")


@router.post("", response_model=ApiResponse[ServerTierOut])
def create_tier(data: ServerTierCreate,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    tier = server_tier_service.create_tier(db, data)
    system_log("server_tier_created", tier_id=str(tier.id), code=tier.code,
               catalog_max=tier.catalog_max, price_cents=tier.price_cents, by_admin=admin.email)
    return ok(ServerTierOut.model_validate(tier), "Server access tier created.")


@router.get("/{tier_id}", response_model=ApiResponse[ServerTierOut])
def get_tier(tier_id: uuid.UUID,
             admin: models.Admin = Depends(_ADMIN),
             db: Session = Depends(get_db)):
    tier = server_tier_service.get_tier(db, tier_id)
    return ok(ServerTierOut.model_validate(tier), "Server access tier retrieved.")


@router.patch("/{tier_id}", response_model=ApiResponse[ServerTierOut])
def update_tier(tier_id: uuid.UUID, data: ServerTierUpdate,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    tier = server_tier_service.update_tier(db, tier_id, data)
    return ok(ServerTierOut.model_validate(tier), "Server access tier updated.")


@router.delete("/{tier_id}", response_model=ApiResponse)
def delete_tier(tier_id: uuid.UUID,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    server_tier_service.delete_tier(db, tier_id)
    return ok(None, "Server access tier deleted.")
