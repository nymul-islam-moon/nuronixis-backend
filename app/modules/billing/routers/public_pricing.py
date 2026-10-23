"""Public, unauthenticated pricing data — for the marketing homepage.

Deliberately a separate router from admin_bundle_pack.py (which is entirely
auth-gated): this exposes only the fields a prospective customer should see
(name, price, duration, messages, products, description) for ACTIVE plans that are flagged show_on_home.
Nothing here ever returns msg_per_skipped_product, cost/
profit internals, or inactive/draft plans — those stay admin-only.
"""
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.api_response import ApiResponse, ok
from app.core.rate_limiting import limiter
from app.modules.billing.repositories import bundle_pack_repo

router = APIRouter(prefix="/api/public/bundle-packs", tags=["public:pricing"])


def _to_public(pack) -> dict:
    return {
        "code": pack.code,
        "name": pack.name,
        "price_bdt": pack.price_bdt,
        "duration_days": pack.duration_days,
        "base_messages": pack.base_messages,
        "max_products": pack.max_products,
        "description": pack.description,
    }


@router.get("", response_model=ApiResponse)
@limiter.limit("60/minute")
def list_public_plans(request: Request, db: Session = Depends(get_db)):
    """Every active plan flagged show_on_home — the exact set shown on the
    homepage pricing section. Active-but-hidden plans stay assignable by
    admin but never appear here. Rate-limited since it's unauthenticated."""
    packs = bundle_pack_repo.list_paginated(db, offset=0, limit=50, only_public=True)
    return ok([_to_public(p) for p in packs], "Plans retrieved.")
