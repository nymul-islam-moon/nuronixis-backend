import uuid
from typing import List, Optional, Tuple
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models
from app.modules.billing.repositories import bundle_pack_repo
from app.schemas_admin import BundlePackCreate, BundlePackUpdate


def list_packs_paginated(db: Session, offset: int, limit: int,
                         search: Optional[str] = None,
                         only_active: bool = False) -> Tuple[List[models.BundlePack], int]:
    items = bundle_pack_repo.list_paginated(db, offset, limit, search, only_active)
    total = bundle_pack_repo.count_filtered(db, search, only_active)
    return items, total


def get_pack(db: Session, pack_id: uuid.UUID) -> models.BundlePack:
    p = bundle_pack_repo.get_by_id(db, pack_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bundle pack not found")
    return p


def create_pack(db: Session, data: BundlePackCreate) -> models.BundlePack:
    if bundle_pack_repo.get_by_code(db, data.code):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"Bundle pack with code '{data.code}' already exists")
    return bundle_pack_repo.create(db, models.BundlePack(**data.model_dump()))


def update_pack(db: Session, pack_id: uuid.UUID, data: BundlePackUpdate) -> models.BundlePack:
    pack = get_pack(db, pack_id)
    changes = data.model_dump(exclude_unset=True)
    return bundle_pack_repo.update(db, pack, changes)


def delete_pack(db: Session, pack_id: uuid.UUID) -> None:
    pack = get_pack(db, pack_id)
    bundle_pack_repo.delete(db, pack)


def compute_grant(pack: models.BundlePack, selected_products: int) -> dict:
    """Slider math per Appendix F.2. selected_products is bounded [0, max_products];
    messages_granted = base_messages + (max_products - selected_products) * msg_per_skipped_product."""
    if selected_products < 0 or selected_products > pack.max_products:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"selected_products must be in [0, {pack.max_products}]")
    skipped = pack.max_products - selected_products
    return {
        "messages_granted": pack.base_messages + skipped * pack.msg_per_skipped_product,
        "upload_slots_granted": selected_products,
        "duration_days_granted": pack.duration_days,
    }
