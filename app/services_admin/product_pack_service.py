import uuid
from typing import List, Optional, Tuple
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models
from app.repositories import product_pack_repo
from app.schemas_admin import ProductPackCreate, ProductPackUpdate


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
    if product_pack_repo.get_by_code(db, data.code):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"Pack with code '{data.code}' already exists")
    return product_pack_repo.create(db, models.ProductPack(**data.model_dump()))


def update_pack(db: Session, pack_id: uuid.UUID, data: ProductPackUpdate) -> models.ProductPack:
    pack = get_pack(db, pack_id)
    return product_pack_repo.update(db, pack, data.model_dump(exclude_unset=True))


def delete_pack(db: Session, pack_id: uuid.UUID) -> None:
    pack = get_pack(db, pack_id)
    product_pack_repo.delete(db, pack)
