import uuid
from typing import List, Optional, Tuple
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models
from app.modules.billing.repositories import product_pack_repo, sku_price_history_repo
from app.schemas_admin import ProductPackCreate, ProductPackUpdate
from app.shared import codes


def list_packs_paginated(db: Session, offset: int, limit: int,
                         search: Optional[str] = None,
                         only_active: bool = False) -> Tuple[List[models.ProductPack], int]:
    items = product_pack_repo.list_paginated(db, offset, limit, search, only_active)
    total = product_pack_repo.count_filtered(db, search, only_active)
    return items, total


def get_pack(db: Session, pack_id: uuid.UUID) -> models.ProductPack:
    p = product_pack_repo.get_by_id(db, pack_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product pack not found")
    return p


def create_pack(db: Session, data: ProductPackCreate) -> models.ProductPack:
    code = codes.generate_unique_code(
        "pack",
        data.display_name,
        lambda c: product_pack_repo.get_by_code(db, c) is None,
    )
    return product_pack_repo.create(db, models.ProductPack(code=code, **data.model_dump()))


def update_pack(db: Session, pack_id: uuid.UUID, data: ProductPackUpdate,
                changed_by_admin_id: Optional[uuid.UUID] = None) -> models.ProductPack:
    pack = get_pack(db, pack_id)
    changes = data.model_dump(exclude_unset=True)
    old_price = pack.price_cents
    updated = product_pack_repo.update(db, pack, changes)
    if "price_cents" in changes and changes["price_cents"] != old_price:
        sku_price_history_repo.record_change(
            db, sku_type="product_pack", sku_id=updated.id, sku_code=updated.code,
            old_price_cents=old_price, new_price_cents=updated.price_cents,
            changed_by_admin_id=changed_by_admin_id,
        )
    return updated


def delete_pack(db: Session, pack_id: uuid.UUID) -> None:
    pack = get_pack(db, pack_id)
    product_pack_repo.delete(db, pack)
