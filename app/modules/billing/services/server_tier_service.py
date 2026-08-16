import uuid
from typing import List, Optional, Tuple
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models
from app.modules.billing.repositories import server_tier_repo, sku_price_history_repo
from app.schemas_admin import ServerTierCreate, ServerTierUpdate
from app.shared import codes


def list_tiers_paginated(db: Session, offset: int, limit: int,
                         search: Optional[str] = None,
                         only_active: bool = False) -> Tuple[List[models.ServerAccessTier], int]:
    items = server_tier_repo.list_paginated(db, offset, limit, search, only_active)
    total = server_tier_repo.count_filtered(db, search, only_active)
    return items, total


def get_tier(db: Session, tier_id: uuid.UUID) -> models.ServerAccessTier:
    t = server_tier_repo.get_by_id(db, tier_id)
    if not t:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server access tier not found")
    return t


def create_tier(db: Session, data: ServerTierCreate) -> models.ServerAccessTier:
    code = codes.generate_unique_code(
        "tier",
        data.display_name,
        lambda c: server_tier_repo.get_by_code(db, c) is None,
    )
    return server_tier_repo.create(db, models.ServerAccessTier(code=code, **data.model_dump()))


def update_tier(db: Session, tier_id: uuid.UUID, data: ServerTierUpdate,
                changed_by_admin_id: Optional[uuid.UUID] = None) -> models.ServerAccessTier:
    tier = get_tier(db, tier_id)
    changes = data.model_dump(exclude_unset=True)
    old_price = tier.price_cents
    updated = server_tier_repo.update(db, tier, changes)
    if "price_cents" in changes and changes["price_cents"] != old_price:
        sku_price_history_repo.record_change(
            db, sku_type="server_tier", sku_id=updated.id, sku_code=updated.code,
            old_price_cents=old_price, new_price_cents=updated.price_cents,
            changed_by_admin_id=changed_by_admin_id,
        )
    return updated


def delete_tier(db: Session, tier_id: uuid.UUID) -> None:
    tier = get_tier(db, tier_id)
    server_tier_repo.delete(db, tier)
