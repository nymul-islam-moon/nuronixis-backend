"""Admin endpoints for reviewing merchant top-up requests (S6.M3)."""
import uuid
from typing import Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.core.api_response import ApiResponse, ok, paginated
from app.schemas_admin import TopUpRequestReview, TopUpRequestOut
from app.modules.billing.services import top_up_request_service
from app.shared.system_log import system_log


router = APIRouter(prefix="/api/admin/topup-requests", tags=["admin:topup-requests"])
_ADMIN = auth.get_current_admin


@router.get("", response_model=ApiResponse)
def list_all(status: Optional[str] = Query(None),
             page_id: Optional[uuid.UUID] = Query(None),
             offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200),
             admin: models.Admin = Depends(_ADMIN),
             db: Session = Depends(get_db)):
    items, total = top_up_request_service.list_all(db, offset, limit, status, page_id)
    out = [TopUpRequestOut.model_validate(r).model_dump() for r in items]
    return paginated(out, total, offset, limit, "Top-up requests retrieved.")


@router.post("/{request_id}/approve", response_model=ApiResponse[TopUpRequestOut])
def approve(request_id: uuid.UUID, review: TopUpRequestReview,
            admin: models.Admin = Depends(_ADMIN),
            db: Session = Depends(get_db)):
    req = top_up_request_service.approve(db, request_id, admin, review)
    system_log("topup_request_approved", request_id=str(req.id), page_id=str(req.page_id),
               by_admin=admin.email, purchase_id=str(req.created_purchase_id))
    return ok(TopUpRequestOut.model_validate(req), "Top-up request approved.")


@router.post("/{request_id}/reject", response_model=ApiResponse[TopUpRequestOut])
def reject(request_id: uuid.UUID, review: TopUpRequestReview,
           admin: models.Admin = Depends(_ADMIN),
           db: Session = Depends(get_db)):
    req = top_up_request_service.reject(db, request_id, admin, review)
    system_log("topup_request_rejected", request_id=str(req.id), page_id=str(req.page_id),
               by_admin=admin.email, note=review.admin_note)
    return ok(TopUpRequestOut.model_validate(req), "Top-up request rejected.")
