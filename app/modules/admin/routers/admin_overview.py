"""Super admin: the whole-project summary — /api/admin/overview."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.modules.admin.services import overview_service

router = APIRouter(prefix="/api/admin", tags=["admin-overview"])


@router.get("/overview")
def overview(admin: models.Admin = Depends(auth.get_current_admin), db: Session = Depends(get_db)):
    return ok(overview_service.overview(db), "Overview retrieved.")
