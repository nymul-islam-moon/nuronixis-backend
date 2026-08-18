"""S6.M18 — merchant read-only subscription views.

Two endpoints:
  GET /api/page/subscription       → current PageAccount snapshot (state,
                                     BundlePack code+name, messages
                                     remaining, server_paid_until, grace
                                     days remaining)
  GET /api/page/bundle-packs       → all active BundlePacks (public plan
                                     info) so the merchant can see what
                                     admin might attach next
"""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.core.api_response import ApiResponse, ok
from app.schemas_admin import BundlePackOut, PageAccountOut
from app.modules.billing.services import bundle_pack_service, page_account_service


router = APIRouter(prefix="/api/page", tags=["page:subscription"])
_PAGE = auth.get_current_page


@router.get("/subscription", response_model=ApiResponse[PageAccountOut])
def get_my_subscription(page: models.Page = Depends(_PAGE),
                        db: Session = Depends(get_db)):
    acc = page_account_service.get_or_ensure(db, page.id)
    return ok(
        PageAccountOut.model_validate(page_account_service.as_out_dict(acc, db)),
        "Subscription retrieved.",
    )


@router.get("/bundle-packs", response_model=ApiResponse)
def list_available_packs(page: models.Page = Depends(_PAGE),
                         db: Session = Depends(get_db)):
    packs, _ = bundle_pack_service.list_packs_paginated(
        db, offset=0, limit=100, only_active=True,
    )
    items = [BundlePackOut.model_validate(p).model_dump() for p in packs]
    return ok(items, "Available packs retrieved.")
