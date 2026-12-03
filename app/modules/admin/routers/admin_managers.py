"""Super admin: manager accounts and the requests they send — /api/admin/managers, /api/admin/manager-requests."""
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
from app.modules.admin.services import manager_request_service, manager_service
from app.modules.ops.services import qa_access

router = APIRouter(prefix="/api/admin", tags=["admin-managers"])
_ADMIN = auth.get_current_admin


class ManagerCreate(BaseModel):
    email: str = Field(max_length=120)
    full_name: str = Field(max_length=120)
    phone: Optional[str] = Field(default=None, max_length=30)
    password: Optional[str] = Field(default=None, max_length=128)


class ManagerUpdate(BaseModel):
    full_name: Optional[str] = Field(default=None, max_length=120)
    phone: Optional[str] = Field(default=None, max_length=30)
    is_active: Optional[bool] = None


class RejectBody(BaseModel):
    note: Optional[str] = Field(default=None, max_length=300)


class ReassignBody(BaseModel):
    manager_id: Optional[uuid.UUID] = None


def _no_qa(request: Request, db: Session) -> None:
    qa_access.guard_test_target(request, db, page_id=uuid.UUID(int=0))   # a QA token never changes these


@router.get("/managers")
def list_managers(params: ListParams = Depends(list_params), active: Optional[bool] = None,
                  admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    """One page of managers: ?offset&limit&q&sort&order&active (sort: created_at, full_name, email, is_active)."""
    items, total = manager_service.list_managers_page(db, params, active)
    return paginated(items, total, params.offset, params.limit, "Managers retrieved.")


@router.post("/managers")
def create_manager(body: ManagerCreate, request: Request, admin: models.Admin = Depends(_ADMIN),
                   db: Session = Depends(get_db)):
    _no_qa(request, db)
    return ok(manager_service.create_manager(db, body.email, body.full_name, body.phone, body.password),
              "Manager created. Copy the password now; it is shown only once.")


@router.put("/managers/{manager_id}")
def update_manager(manager_id: uuid.UUID, body: ManagerUpdate, request: Request,
                   admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    _no_qa(request, db)
    return ok(manager_service.update_manager(db, manager_id, body.full_name, body.phone, body.is_active),
              "Manager updated.")


@router.delete("/managers/{manager_id}")
def delete_manager(manager_id: uuid.UUID, request: Request, admin: models.Admin = Depends(_ADMIN),
                   db: Session = Depends(get_db)):
    _no_qa(request, db)
    result = manager_service.delete_manager(db, manager_id)
    n = result["pages_unassigned"]
    return ok(result, f"Manager deleted. {n} Page{'s' if n != 1 else ''} now ha{'ve' if n != 1 else 's'} no manager.")


@router.post("/managers/{manager_id}/reset-password")
def reset_password(manager_id: uuid.UUID, request: Request, admin: models.Admin = Depends(_ADMIN),
                   db: Session = Depends(get_db)):
    _no_qa(request, db)
    return ok(manager_service.reset_password(db, manager_id), "Password reset. Copy it now; it is shown only once.")


@router.put("/pages/{page_id}/manager")
def reassign_page(page_id: uuid.UUID, body: ReassignBody, request: Request,
                  admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    _no_qa(request, db)
    return ok(manager_service.reassign_page(db, page_id, body.manager_id), "Page reassigned.")


@router.get("/manager-requests")
def list_requests(params: ListParams = Depends(list_params), status: Optional[str] = None,
                  admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    """One page of manager requests: ?offset&limit&q&sort&order&status. `pending` counts all waiting requests."""
    items, total, pending = manager_request_service.list_for_admin(db, params, status)
    response = paginated(items, total, params.offset, params.limit, "Requests retrieved.")
    response.data["pending"] = pending
    return response


@router.post("/manager-requests/{request_id}/approve")
def approve(request_id: uuid.UUID, request: Request, admin: models.Admin = Depends(_ADMIN),
            db: Session = Depends(get_db)):
    _no_qa(request, db)
    return ok(manager_request_service.approve(db, request_id, admin), "Approved and done.")


@router.post("/manager-requests/{request_id}/reject")
def reject(request_id: uuid.UUID, body: RejectBody, request: Request, admin: models.Admin = Depends(_ADMIN),
           db: Session = Depends(get_db)):
    _no_qa(request, db)
    return ok(manager_request_service.reject(db, request_id, admin, body.note), "Request rejected.")
