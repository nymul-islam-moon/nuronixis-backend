"""Admin CRUD for BundlePack — the unified subscription SKU (S6.M6, Appendix F)."""
import uuid
from typing import Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.schemas_admin import BundlePackCreate, BundlePackUpdate, BundlePackOut
from app.modules.billing.services import bundle_pack_service, server_capacity_service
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
