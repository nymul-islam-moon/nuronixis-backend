"""Admin: Page owners' account deletion requests — /api/admin/deletion-requests."""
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
from app.modules.ops.services import qa_access
from app.modules.pages.services import deletion_request_service as svc

router = APIRouter(prefix="/api/admin/deletion-requests", tags=["admin-deletion-requests"])


class RejectBody(BaseModel):
    note: Optional[str] = Field(default=None, max_length=300)


@router.get("")
def list_requests(params: ListParams = Depends(list_params), status: Optional[str] = None,
                  admin: models.Admin = Depends(auth.get_current_admin), db: Session = Depends(get_db)):
    """One page of deletion requests: ?offset&limit&q&sort&order&status. `pending` counts all waiting requests."""
    items, total, pending = svc.list_for_admin(db, params, status)
    response = paginated(items, total, params.offset, params.limit, "Deletion requests retrieved.")
    response.data["pending"] = pending
    return response


@router.post("/{request_id}/approve")
def approve(request_id: uuid.UUID, request: Request, admin: models.Admin = Depends(auth.get_current_admin),
            db: Session = Depends(get_db)):
    qa_access.guard_test_target(request, db, page_id=request_id)      # a QA token can never approve
    row = svc.approve(db, request_id, admin.email)
    return ok(svc.payload(row), f"Approved. The owner can delete the account for {svc.APPROVAL_DAYS} days.")


@router.post("/{request_id}/reject")
def reject(request_id: uuid.UUID, body: RejectBody, request: Request,
           admin: models.Admin = Depends(auth.get_current_admin), db: Session = Depends(get_db)):
    qa_access.guard_test_target(request, db, page_id=request_id)
    row = svc.reject(db, request_id, admin.email, body.note)
    return ok(svc.payload(row), "Request rejected.")
