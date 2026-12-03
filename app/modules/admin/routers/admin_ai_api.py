"""Super admin: AI API keys — /api/admin/ai-api."""
from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok, paginated
from app.core.list_query import ListParams, list_params
from app.core.database import get_db
from app.modules.admin.services import ai_credential_service as svc, ai_health_service as health
from app.modules.ops.services import qa_access

router = APIRouter(prefix="/api/admin/ai-api", tags=["admin-ai-api"])
_ADMIN = auth.get_current_admin


class KeyCreate(BaseModel):
    label: str = Field(max_length=80)
    api_key: str = Field(max_length=400)


class KeyUpdate(BaseModel):
    label: Optional[str] = Field(default=None, max_length=80)
    api_key: Optional[str] = Field(default=None, max_length=400)


def _no_qa(request: Request, db: Session) -> None:
    qa_access.guard_test_target(request, db, page_id=uuid.UUID(int=0))   # a QA token never changes these


@router.get("")
def list_keys(params: ListParams = Depends(list_params), admin: models.Admin = Depends(_ADMIN),
              db: Session = Depends(get_db)):
    """One page of keys: ?offset&limit&q&sort&order (sort: created_at, label, status, is_active)."""
    items, total = svc.list_keys_page(db, params)
    return paginated(items, total, params.offset, params.limit, "AI API keys retrieved.")


@router.get("/health")
def ai_health(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(health.summary(db), "AI API health retrieved.")


@router.get("/errors")
def ai_errors(params: ListParams = Depends(list_params), admin: models.Admin = Depends(_ADMIN),
              db: Session = Depends(get_db)):
    """One page of grouped errors: ?offset&limit&q&sort&order (sort: last_seen, first_seen, count, kind)."""
    items, total = health.list_errors_page(db, params)
    return paginated(items, total, params.offset, params.limit, "AI API errors retrieved.")


@router.delete("/errors")
def clear_ai_errors(request: Request, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    _no_qa(request, db)
    return ok({"cleared": health.clear_errors(db)}, "AI API errors cleared.")


@router.post("")
def create_key(body: KeyCreate, request: Request, admin: models.Admin = Depends(_ADMIN),
               db: Session = Depends(get_db)):
    _no_qa(request, db)
    return ok(svc.create(db, body.label, body.api_key), "Key added. Press Check to test it.")


@router.put("/{credential_id}")
def update_key(credential_id: uuid.UUID, body: KeyUpdate, request: Request,
               admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    _no_qa(request, db)
    return ok(svc.update(db, credential_id, body.label, body.api_key), "Key updated.")


@router.post("/{credential_id}/check")
def check_key(credential_id: uuid.UUID, request: Request, admin: models.Admin = Depends(_ADMIN),
              db: Session = Depends(get_db)):
    _no_qa(request, db)
    return ok(health.check(db, credential_id), "Key checked.")


@router.post("/{credential_id}/activate")
def activate_key(credential_id: uuid.UUID, request: Request, admin: models.Admin = Depends(_ADMIN),
                 db: Session = Depends(get_db)):
    _no_qa(request, db)
    return ok(svc.activate(db, credential_id), "This key is now active.")


@router.post("/{credential_id}/deactivate")
def deactivate_key(credential_id: uuid.UUID, request: Request, admin: models.Admin = Depends(_ADMIN),
                   db: Session = Depends(get_db)):
    _no_qa(request, db)
    return ok(svc.deactivate(db, credential_id), "This key is now off. The bot uses no AI until a key is turned on.")


@router.delete("/{credential_id}")
def delete_key(credential_id: uuid.UUID, request: Request, admin: models.Admin = Depends(_ADMIN),
               db: Session = Depends(get_db)):
    _no_qa(request, db)
    svc.delete(db, credential_id)
    return ok({"id": str(credential_id)}, "Key deleted.")
