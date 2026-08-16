"""Admin CRUD for the Message Packs catalog (SKU 3, blueprint section 6 (Message Pack))."""
import uuid
from typing import Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.schemas_admin import MessagePackCreate, MessagePackUpdate, MessagePackOut
from app.modules.billing.services import message_pack_service
from app.core.api_response import ApiResponse, ok, paginated
from app.shared.system_log import system_log

router = APIRouter(prefix="/api/admin/message-packs", tags=["admin:message-packs"])
_ADMIN = auth.get_current_admin


@router.get("", response_model=ApiResponse)
def list_packs(
    offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=200),
    search: Optional[str] = Query(None),
    only_active: bool = Query(False),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    packs, total = message_pack_service.list_packs_paginated(db, offset, limit, search, only_active)
    items = [MessagePackOut.model_validate(p).model_dump() for p in packs]
    return paginated(items, total, offset, limit, "Message packs retrieved.")


@router.post("", response_model=ApiResponse[MessagePackOut])
def create_pack(data: MessagePackCreate,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    pack = message_pack_service.create_pack(db, data)
    system_log("message_pack_created", pack_id=str(pack.id), code=pack.code,
               messages=pack.messages, price_cents=pack.price_cents, by_admin=admin.email)
    return ok(MessagePackOut.model_validate(pack), "Message pack created.")


@router.get("/{pack_id}", response_model=ApiResponse[MessagePackOut])
def get_pack(pack_id: uuid.UUID,
             admin: models.Admin = Depends(_ADMIN),
             db: Session = Depends(get_db)):
    pack = message_pack_service.get_pack(db, pack_id)
    return ok(MessagePackOut.model_validate(pack), "Message pack retrieved.")


@router.patch("/{pack_id}", response_model=ApiResponse[MessagePackOut])
def update_pack(pack_id: uuid.UUID, data: MessagePackUpdate,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    pack = message_pack_service.update_pack(db, pack_id, data)
    return ok(MessagePackOut.model_validate(pack), "Message pack updated.")


@router.delete("/{pack_id}", response_model=ApiResponse)
def delete_pack(pack_id: uuid.UUID,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    message_pack_service.delete_pack(db, pack_id)
    return ok(None, "Message pack deleted.")
