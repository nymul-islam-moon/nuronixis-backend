import re
import uuid
from datetime import datetime
from typing import List, Optional, Tuple
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models
from app.modules.billing.repositories import bundle_pack_repo
from app.schemas_admin import BundlePackCreate, BundlePackUpdate


def list_packs_paginated(db: Session, offset: int, limit: int,
                         search: Optional[str] = None,
                         only_active: bool = False,
                         only_public: bool = False, sort: str = "sort_order", order: str = "asc",
                         active: Optional[bool] = None) -> Tuple[List[models.BundlePack], int]:
    items = bundle_pack_repo.list_paginated(db, offset, limit, search, only_active, only_public, sort, order, active)
    total = bundle_pack_repo.count_filtered(db, search, only_active, only_public, active)
    return items, total


def list_packs_for_page(db: Session, page: models.Page) -> List[models.BundlePack]:
    """The plans this shop owner sees: those with no rule, plus those whose "with us for at least N days" the Page meets.
    Days are counted as on the shop dashboard ("With Nuronixis"), from the day the Page was added."""
    from app.modules.site.services import journey_service
    return bundle_pack_repo.list_for_page(db, journey_service.days_since(page.created_at or datetime.utcnow()))


def get_pack(db: Session, pack_id: uuid.UUID) -> models.BundlePack:
    p = bundle_pack_repo.get_by_id(db, pack_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bundle pack not found")
    return p


def _slugify(name: str) -> str:
    slug = name.lower().strip()
    slug = re.sub(r"[^\w\s-]", "", slug)
    slug = re.sub(r"[\s_-]+", "_", slug)
    return slug.strip("_") or "pack"


def _unique_code(db: Session, base: str) -> str:
    code = base
    n = 1
    while bundle_pack_repo.get_by_code(db, code):
        code = f"{base}_{n}"
        n += 1
    return code


def _auto_ratio(base_messages: int, max_products: int) -> int:
    """Bonus messages per skipped slot = 25% of (base_messages / max_products).
    Worst case extra API cost is always ~2-3% of any pack price — always profitable."""
    if max_products == 0:
        return 0
    return round(base_messages / max_products * 0.25)


def create_pack(db: Session, data: BundlePackCreate) -> models.BundlePack:
    pack_data = data.model_dump()
    pack_data["code"] = _unique_code(db, _slugify(data.name))
    pack_data["msg_per_skipped_product"] = _auto_ratio(data.base_messages, data.max_products)
    return bundle_pack_repo.create(db, models.BundlePack(**pack_data))


def update_pack(db: Session, pack_id: uuid.UUID, data: BundlePackUpdate) -> models.BundlePack:
    pack = get_pack(db, pack_id)
    changes = data.model_dump(exclude_unset=True)
    new_messages = changes.get("base_messages", pack.base_messages)
    new_products = changes.get("max_products", pack.max_products)
    changes["msg_per_skipped_product"] = _auto_ratio(new_messages, new_products)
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


def get_pack_by_code(db: Session, code: str):
    return bundle_pack_repo.get_by_code(db, code)
