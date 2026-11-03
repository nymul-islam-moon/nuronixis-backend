"""Admin: questions the bot could not answer and handed to an expert (kept 30 days) — /api/admin/handoff-log."""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.modules.customers.services import flag_service

router = APIRouter(prefix="/api/admin/handoff-log", tags=["admin-handoff-log"])


@router.get("", summary="Questions the bot could not answer")
def handoff_log(offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500),
                admin: models.Admin = Depends(auth.get_current_admin), db: Session = Depends(get_db)):
    rows = flag_service.handoff_log(db, offset, limit)
    return ok({"items": [{"id": str(r.id), "page_id": str(r.page_id), "reason": r.reason, "question": r.question,
                          "created_at": r.created_at.isoformat() + "Z"} for r in rows]}, "Handoff log retrieved.")
