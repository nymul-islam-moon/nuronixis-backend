"""Page-owner-facing read-only SKU catalog (S6.M3).

Merchants need to see the SKU options before submitting a top-up request.
Only `is_active` rows are returned; no create/update/delete surface.
"""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.core.api_response import ApiResponse, ok
from app.modules.billing.services import (
    server_tier_service, product_pack_service, message_pack_service,
)


router = APIRouter(prefix="/api/page/catalog", tags=["page:catalog"])
_PAGE = auth.get_current_page


def _tier_out(t):
    return {
        "id": str(t.id), "code": t.code, "display_name": t.display_name,
        "duration_days": t.duration_days, "catalog_max": t.catalog_max,
        "price_cents": t.price_cents, "is_active": t.is_active,
    }


def _pack_out(p):
    return {
        "id": str(p.id), "code": p.code, "display_name": p.display_name,
        "product_slots": getattr(p, "product_slots", None),
        "messages": getattr(p, "messages", None),
        "price_cents": p.price_cents, "is_active": p.is_active,
    }


@router.get("/server-access-tiers", response_model=ApiResponse)
def list_tiers(page: models.Page = Depends(_PAGE), db: Session = Depends(get_db)):
    items, _ = server_tier_service.list_tiers_paginated(db, 0, 500, only_active=True)
    return ok([_tier_out(t) for t in items], "Server tiers retrieved.")


@router.get("/product-packs", response_model=ApiResponse)
def list_product_packs(page: models.Page = Depends(_PAGE), db: Session = Depends(get_db)):
    items, _ = product_pack_service.list_packs_paginated(db, 0, 500, only_active=True)
    return ok([_pack_out(p) for p in items], "Product packs retrieved.")


@router.get("/message-packs", response_model=ApiResponse)
def list_message_packs(page: models.Page = Depends(_PAGE), db: Session = Depends(get_db)):
    items, _ = message_pack_service.list_packs_paginated(db, 0, 500, only_active=True)
    return ok([_pack_out(p) for p in items], "Message packs retrieved.")
