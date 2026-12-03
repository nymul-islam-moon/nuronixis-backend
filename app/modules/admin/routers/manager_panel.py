"""The manager panel API — /api/manager/*.

Every route needs an active manager account (auth.get_current_manager) and only ever touches the manager's own
Pages, looked up by manager_id on the server. A manager never calls /api/admin/*: those routes answer 403.
Deleting, money and top-ups are requests the super admin approves.
"""
from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import models, schemas
from app.core import auth
from app.core.api_response import ok, paginated
from app.core.list_query import ListParams, list_params
from app.core.database import get_db
from app.modules.admin.services import manager_request_service, manager_service, manager_view_service
from app.modules.pages.services import bot_switch_service, meta_data_check_service, page_service

router = APIRouter(prefix="/api/manager", tags=["manager"])
_M = auth.get_current_manager


class ProfileBody(BaseModel):
    full_name: Optional[str] = Field(default=None, max_length=120)
    phone: Optional[str] = Field(default=None, max_length=30)


class PasswordBody(BaseModel):
    current_password: str
    new_password: str = Field(max_length=128)


class RequestBody(BaseModel):
    kind: str
    data: dict = Field(default_factory=dict)


@router.get("/me")
def me(manager: models.Admin = Depends(_M)):
    return ok(manager_service.serialize(manager), "Profile retrieved.")


@router.put("/me")
def update_me(body: ProfileBody, manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    return ok(manager_service.update_profile(db, manager, body.full_name, body.phone), "Profile updated.")


@router.post("/me/password")
def change_password(body: PasswordBody, manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    manager_service.change_password(db, manager, body.current_password, body.new_password)
    return ok(None, "Password changed.")


@router.get("/pages")
def list_pages(params: ListParams = Depends(list_params),
               meta: Optional[bool] = Query(None),
               manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    """The manager's own Pages, one page at a time (?offset&limit&q&sort&order&meta)."""
    pages, total = page_service.list_pages_page(db, params, manager_id=manager.id, meta=meta)
    rows = [manager_view_service.page_row(db, p) for p in pages]
    return paginated(rows, total, params.offset, params.limit, "Pages retrieved.")


@router.post("/pages")
def register_page(data: schemas.PageCreate, manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    result = page_service.register_page(db, data, manager, manager_id=manager.id)
    return ok({"page_id": str(result["page_id"]), "page_username": result["page_username"],
               "generated_password": result["generated_password"]},
              "Page registered. Give the owner the username and password; they connect their Facebook Page themselves.")


@router.get("/pages/{page_id}")
def page_detail(page_id: uuid.UUID, manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    page = page_service.get_manager_page_or_404(db, page_id, manager.id)
    return ok(manager_view_service.page_detail(db, page), "Page retrieved.")


@router.get("/pages/{page_id}/connection")
def page_connection(page_id: uuid.UUID, manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    """Live check that the Page is connected to Meta (the same check as the admin's "Check Status", without
    the token details): status is healthy, not_connected, token_invalid or error."""
    page_service.get_manager_page_or_404(db, page_id, manager.id)
    h = page_service.webhook_health(db, page_id)
    return ok({"status": h["status"], "message": h["message"]}, "Connection checked.")


@router.get("/pages/{page_id}/meta-data")
def page_meta_data(page_id: uuid.UUID, manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    """The same live Meta check the super admin has (what Meta itself says about the Page), for an own Page."""
    page_service.get_manager_page_or_404(db, page_id, manager.id)
    return ok(_for_manager(meta_data_check_service.check(db, page_id)), "Meta data read.")


@router.post("/pages/{page_id}/meta-data/refresh-subscription")
def page_meta_data_refresh(page_id: uuid.UUID, manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    """Subscribe the own Page to the webhook events again (real Meta call), then read everything back."""
    page_service.get_manager_page_or_404(db, page_id, manager.id)
    return ok(_for_manager(meta_data_check_service.refresh_subscription(db, page_id)), "Subscription refreshed.")


def _for_manager(result: dict) -> dict:
    """The Meta developer dashboard link is for the app owner (the super admin), not for managers."""
    return {**result, "dashboard_url": None}


@router.get("/pages/{page_id}/products")
def page_products(page_id: uuid.UUID, params: ListParams = Depends(list_params),
                  manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    page_service.get_manager_page_or_404(db, page_id, manager.id)
    items, total = manager_view_service.products(db, page_id, params)
    return paginated(items, total, params.offset, params.limit, "Products retrieved.")


class BotOff(BaseModel):
    off: bool


@router.put("/pages/{page_id}/bot")
def set_page_bot(page_id: uuid.UUID, body: BotOff, manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    """The manager's own entry in the bot off-list, for one of the manager's own pages."""
    page_service.get_manager_page_or_404(db, page_id, manager.id)
    p = (bot_switch_service.turn_off if body.off else bot_switch_service.turn_on)(db, page_id, "manager")
    return ok(bot_switch_service.state(p, "manager"),
              "The bot is off for this page." if body.off else "The manager's switch is on.")


@router.get("/packages")
def packages(manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    return ok(manager_view_service.packages(db), "Packages retrieved.")


@router.get("/requests")
def my_requests(params: ListParams = Depends(list_params), status: Optional[str] = None,
                page_id: Optional[uuid.UUID] = None, manager: models.Admin = Depends(_M),
                db: Session = Depends(get_db)):
    """One page of this manager's requests, newest first (?status, ?page_id narrow it)."""
    items, total = manager_request_service.list_for_manager(db, manager.id, params, status, page_id)
    return paginated(items, total, params.offset, params.limit, "Requests retrieved.")


@router.delete("/requests/{request_id}")
def cancel_request(request_id: uuid.UUID, manager: models.Admin = Depends(_M), db: Session = Depends(get_db)):
    """Cancel a pending request, or delete a rejected one. Both remove it."""
    result = manager_request_service.cancel(db, manager, request_id)
    return ok(result, "Request cancelled." if result["cancelled"] else "Request deleted.")


@router.post("/pages/{page_id}/requests")
def create_request(page_id: uuid.UUID, body: RequestBody, manager: models.Admin = Depends(_M),
                   db: Session = Depends(get_db)):
    row = manager_request_service.create(db, manager, page_id, body.kind, body.data)
    return ok(row, "Request sent. The super admin will review it.")
