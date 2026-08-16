"""Admin endpoints for the adaptive multi-vector pipeline.

Provides observability (tier/status counts, product listings) and the
reprocess trigger so admins can re-run the classify -> normalize -> embed
flow on any subset of products without a CSV re-upload. All endpoints
scope by page_id because Products belong to a Page.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ApiResponse, ok, paginated
from app.core.database import get_db
from app.modules.catalog.repositories import adaptive_repo
from app.modules.catalog.services.search.adaptive import admin_service
from app.shared.system_log import system_log

router = APIRouter(prefix="/api/admin/adaptive", tags=["admin:adaptive"])
_ADMIN = auth.get_current_admin


class ReprocessRequest(BaseModel):
    page_id: uuid.UUID | None = None
    product_ids: list[uuid.UUID] | None = None
    status: str | None = Field(default=None, description="ok | partial | failed | unprocessed")
    tier: str | None = Field(default=None, description="thin | normal | heavy")
    include_unprocessed: bool = True
    limit: int = Field(default=100, ge=1, le=1000)


@router.get("/overview", response_model=ApiResponse)
def overview(
    page_id: uuid.UUID | None = Query(default=None),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    return ok(admin_service.get_overview(db, page_id), "Adaptive overview retrieved.")


@router.get("/products", response_model=ApiResponse)
def products(
    page_id: uuid.UUID | None = Query(default=None),
    status: str | None = Query(default=None, description="ok | partial | failed | unprocessed"),
    tier: str | None = Query(default=None, description="thin | normal | heavy"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=500),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    items, total = adaptive_repo.list_products(
        db,
        page_id=page_id,
        status=status,
        tier=tier,
        offset=offset,
        limit=limit,
    )
    out = [
        {
            "id": str(p.id),
            "page_id": str(p.page_id),
            "product_name": p.product_name,
            "category": p.category,
            "normalization_tier": p.normalization_tier,
            "normalization_status": p.normalization_status,
            "notes_count": len(p.normalization_notes or []),
            "has_identity_vec": p.vec_identity is not None,
            "has_semantic_vec": p.vec_semantic is not None,
            "has_full_vec": p.vec_full is not None,
            "updated_at": p.updated_at.isoformat() if p.updated_at else None,
        }
        for p in items
    ]
    return paginated(out, total, offset, limit, "Adaptive product list retrieved.")


@router.post("/reprocess", response_model=ApiResponse)
def reprocess(
    payload: ReprocessRequest,
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    result = admin_service.reprocess_products(
        db,
        page_id=payload.page_id,
        product_ids=payload.product_ids,
        status=payload.status,
        tier=payload.tier,
        include_unprocessed=payload.include_unprocessed,
        limit=payload.limit,
    )
    system_log(
        "adaptive_reprocess",
        by_admin=admin.email,
        page_id=str(payload.page_id) if payload.page_id else None,
        selected=result["selected"],
        updated=result["updated"],
        failed=result["failed"],
    )
    return ok(result, f"Reprocess complete: updated={result['updated']}, failed={result['failed']}")


@router.post("/query-cache/clear", response_model=ApiResponse)
def clear_query_cache(admin: models.Admin = Depends(_ADMIN)):
    removed = admin_service.clear_query_expansion_cache()
    system_log("adaptive_query_cache_cleared", by_admin=admin.email, removed=removed)
    return ok({"removed_entries": removed}, "Query expansion cache cleared.")
