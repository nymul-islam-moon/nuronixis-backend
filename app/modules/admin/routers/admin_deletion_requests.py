"""Admin: Page deletions scheduled by Page owners — /api/admin/deletion-requests (read only).

A Page owner's deletion is removed automatically within 24 hours, so the admin only sees what is scheduled."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok, paginated
from app.core.list_query import ListParams, list_params
from app.core.database import get_db
from app.modules.pages.services import deletion_request_service as svc

router = APIRouter(prefix="/api/admin/deletion-requests", tags=["admin-deletion-requests"])


@router.get("")
def list_requests(params: ListParams = Depends(list_params),
                  admin: models.Admin = Depends(auth.get_current_admin), db: Session = Depends(get_db)):
    """One page of the scheduled deletions: ?offset&limit&q&sort&order. `scheduled` counts all of them."""
    items, total, scheduled = svc.list_for_admin(db, params)
    response = paginated(items, total, params.offset, params.limit, "Scheduled deletions retrieved.")
    response.data["scheduled"] = scheduled
    return response
