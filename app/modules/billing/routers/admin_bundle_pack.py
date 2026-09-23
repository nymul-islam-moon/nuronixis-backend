"""Admin CRUD for BundlePack — the unified subscription SKU (S6.M6, Appendix F)."""
import uuid
from typing import Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.schemas_admin import BundlePackCreate, BundlePackUpdate, BundlePackOut
from app.modules.billing.services import bundle_pack_service, server_capacity_service, plan_cost_service
from app.core.api_response import ApiResponse, ok, paginated
from app.shared.system_log import system_log

router = APIRouter(prefix="/api/admin/bundle-packs", tags=["admin:bundle-packs"])
_ADMIN = auth.get_current_admin


def _with_capacity(db: Session, pack: models.BundlePack, exclude_page_id: Optional[uuid.UUID] = None) -> dict:
    """Attach live capacity status to one pack's payload — two independent
    gates: storage (Phase 3) and worker-slot (worker-allocation redesign).
    exclude_page_id — pass the page being (re-)assigned so its own current
    allocation isn't counted against itself in either check."""
    out = BundlePackOut.model_validate(pack).model_dump()
    cap = server_capacity_service.capacity_for_plan(db, pack.max_products, exclude_page_id=exclude_page_id)
    out["capacity_configured"] = cap["configured"]
    out["capacity_activatable_now"] = cap["activatable_now"]
    out["capacity_blocked"] = cap["blocked"]
    out["capacity_message"] = cap["message"]

    slots = server_capacity_service.slots_for_plan(
        db, pack.code, pack.worker_weight, exclude_page_id=exclude_page_id
    )
    out["worker_room_configured"] = slots["configured"]
    out["worker_page_slots"] = slots["page_slots"]
    out["worker_slots_used"] = slots["slots_used"]
    out["worker_slots_blocked"] = slots["blocked"]
    out["worker_slots_message"] = slots["message"]

    cost = plan_cost_service.compute_plan_cost(
        db, pack.price_bdt, pack.duration_days, pack.base_messages,
        pack.max_products, pack.worker_weight,
    )
    out["cost_configured"] = cost.configured
    out["cost_message_bdt"] = cost.message_cost_bdt if cost.configured else None
    out["cost_product_bdt"] = cost.product_cost_bdt if cost.configured else None
    out["cost_storage_bdt"] = cost.storage_cost_bdt if cost.configured else None
    out["cost_worker_bdt"] = cost.worker_cost_bdt if cost.configured else None
    out["cost_total_bdt"] = cost.total_cost_bdt if cost.configured else None
    out["cost_profit_bdt"] = cost.profit_bdt if cost.configured else None
    out["cost_margin_pct"] = cost.margin_pct
    out["cost_verdict"] = cost.verdict
    out["cost_message"] = cost.message
    return out


@router.get("", response_model=ApiResponse)
def list_packs(
    offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=200),
    search: Optional[str] = Query(None),
    only_active: bool = Query(False),
    for_page_id: Optional[uuid.UUID] = Query(
        None, description="Exclude this page's own current allocation from capacity math (re-assignment)."
    ),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    packs, total = bundle_pack_service.list_packs_paginated(db, offset, limit, search, only_active)
    items = [_with_capacity(db, p, exclude_page_id=for_page_id) for p in packs]
    return paginated(items, total, offset, limit, "Bundle packs retrieved.")


@router.get("/cost-preview", response_model=ApiResponse)
def cost_preview(
    price_bdt: int = Query(...),
    duration_days: int = Query(...),
    base_messages: int = Query(...),
    max_products: int = Query(...),
    worker_weight: int = Query(1),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    """Live worst-case cost/profit for values the admin is still typing into
    the create/edit form — same math _with_capacity attaches to a saved
    pack, exposed standalone so the form can preview before saving."""
    cost = plan_cost_service.compute_plan_cost(
        db, price_bdt, duration_days, base_messages, max_products, worker_weight,
    )
    return ok({
        "configured": cost.configured,
        "message_bdt": cost.message_cost_bdt if cost.configured else None,
        "product_bdt": cost.product_cost_bdt if cost.configured else None,
        "storage_bdt": cost.storage_cost_bdt if cost.configured else None,
        "worker_bdt": cost.worker_cost_bdt if cost.configured else None,
        "total_bdt": cost.total_cost_bdt if cost.configured else None,
        "profit_bdt": cost.profit_bdt if cost.configured else None,
        "margin_pct": cost.margin_pct,
        "verdict": cost.verdict,
        "message": cost.message,
    }, "Plan cost preview computed.")


@router.get("/message-suggestion", response_model=ApiResponse)
def message_suggestion(
    customers_per_day: int = Query(..., ge=0),
    duration_days: int = Query(..., ge=1),
    admin: models.Admin = Depends(_ADMIN),
):
    """Suggest base_messages from the admin's own estimate of daily customer
    volume for a page on this plan — see plan_cost_service module note on
    why this isn't a fully-automatic platform-wide standard yet (only one
    real conversation has been logged so far)."""
    s = plan_cost_service.suggest_base_messages(customers_per_day, duration_days)
    return ok({
        "suggested_messages": s.suggested_messages,
        "customers_per_day": s.customers_per_day,
        "duration_days": s.duration_days,
        "messages_per_conversation": s.messages_per_conversation,
        "note": s.note,
    }, "Message suggestion computed.")


@router.post("", response_model=ApiResponse)
def create_pack(data: BundlePackCreate,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    pack = bundle_pack_service.create_pack(db, data)
    system_log("bundle_pack_created", pack_id=str(pack.id), code=pack.code,
               price_bdt=pack.price_bdt, duration_days=pack.duration_days,
               base_messages=pack.base_messages, max_products=pack.max_products,
               by_admin=admin.email)
    return ok(_with_capacity(db, pack), "Bundle pack created.")


@router.get("/{pack_id}", response_model=ApiResponse)
def get_pack(pack_id: uuid.UUID,
             admin: models.Admin = Depends(_ADMIN),
             db: Session = Depends(get_db)):
    pack = bundle_pack_service.get_pack(db, pack_id)
    return ok(_with_capacity(db, pack), "Bundle pack retrieved.")


@router.patch("/{pack_id}", response_model=ApiResponse)
def update_pack(pack_id: uuid.UUID, data: BundlePackUpdate,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    pack = bundle_pack_service.update_pack(db, pack_id, data)
    system_log("bundle_pack_updated", pack_id=str(pack.id), code=pack.code,
               changes=list(data.model_dump(exclude_unset=True).keys()),
               by_admin=admin.email)
    return ok(_with_capacity(db, pack), "Bundle pack updated.")


@router.delete("/{pack_id}", response_model=ApiResponse)
def delete_pack(pack_id: uuid.UUID,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    pack = bundle_pack_service.get_pack(db, pack_id)
    bundle_pack_service.delete_pack(db, pack_id)
    system_log("bundle_pack_deleted", pack_id=str(pack_id), code=pack.code, by_admin=admin.email)
    return ok(None, "Bundle pack deleted.")
