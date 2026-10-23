"""S6.M18 — merchant read-only subscription views.

Two endpoints:
  GET /api/page/subscription       → current PageAccount snapshot (state,
                                     BundlePack code+name, messages
                                     remaining, server_paid_until, grace
                                     days remaining)
  GET /api/page/bundle-packs       → all public BundlePacks (active + show_on_home; public plan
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
from app.modules.billing.services import (
    bundle_pack_service, page_account_service, subscription_history_service,
)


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
        db, offset=0, limit=100, only_public=True,
    )
    items = [BundlePackOut.model_validate(p).model_dump() for p in packs]
    return ok(items, "Available packs retrieved.")


@router.get("/subscription-history", response_model=ApiResponse)
def get_my_subscription_history(page: models.Page = Depends(_PAGE),
                                db: Session = Depends(get_db)):
    """Period-grouped history for the signed-in page. Identical payload to the
    admin endpoint — the frontend renders both with one component, the admin
    view just adds a page picker on top."""
    return ok(subscription_history_service.get_history(db, page.id),
              "Subscription history retrieved.")


@router.get("/subscription-alerts", response_model=ApiResponse)
def get_my_subscription_alerts(page: models.Page = Depends(_PAGE),
                               db: Session = Depends(get_db)):
    """Banner state for the owner dashboard — expiry / low-balance / paused.
    Computed on read; there is no cron and no notification behind this."""
    return ok(subscription_history_service.get_alerts(db, page.id),
              "Subscription alerts retrieved.")
