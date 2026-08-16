import uuid
from typing import List, Optional, Tuple
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models
from app.modules.billing.repositories import message_pack_repo, sku_price_history_repo
from app.schemas_admin import MessagePackCreate, MessagePackUpdate
from app.shared import codes


def list_packs_paginated(db: Session, offset: int, limit: int,
                         search: Optional[str] = None,
                         only_active: bool = False) -> Tuple[List[models.MessagePack], int]:
    items = message_pack_repo.list_paginated(db, offset, limit, search, only_active)
    total = message_pack_repo.count_filtered(db, search, only_active)
    return items, total


def get_pack(db: Session, pack_id: uuid.UUID) -> models.MessagePack:
    p = message_pack_repo.get_by_id(db, pack_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message pack not found")
    return p


def create_pack(db: Session, data: MessagePackCreate) -> models.MessagePack:
    code = codes.generate_unique_code(
        "msg",
        data.display_name,
        lambda c: message_pack_repo.get_by_code(db, c) is None,
    )
    return message_pack_repo.create(db, models.MessagePack(code=code, **data.model_dump()))


def update_pack(db: Session, pack_id: uuid.UUID, data: MessagePackUpdate,
                changed_by_admin_id: Optional[uuid.UUID] = None) -> models.MessagePack:
    pack = get_pack(db, pack_id)
    changes = data.model_dump(exclude_unset=True)
    old_price = pack.price_cents
    updated = message_pack_repo.update(db, pack, changes)
    if "price_cents" in changes and changes["price_cents"] != old_price:
        sku_price_history_repo.record_change(
            db, sku_type="message_pack", sku_id=updated.id, sku_code=updated.code,
            old_price_cents=old_price, new_price_cents=updated.price_cents,
            changed_by_admin_id=changed_by_admin_id,
        )
    return updated


def delete_pack(db: Session, pack_id: uuid.UUID) -> None:
    pack = get_pack(db, pack_id)
    message_pack_repo.delete(db, pack)
