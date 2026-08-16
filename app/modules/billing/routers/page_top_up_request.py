"""Page-owner endpoints for merchant top-up requests (S6.M3).

The page owner creates a request naming the SKU + amount + payment method +
optional bKash/bank reference. Admin reviews via admin_top_up_request.
"""
import uuid
from typing import Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.core.api_response import ApiResponse, ok, paginated
from app.schemas_admin import TopUpRequestCreate, TopUpRequestOut
from app.modules.billing.services import top_up_request_service
from app.shared.system_log import system_log


router = APIRouter(prefix="/api/page/topup-requests", tags=["page:topup-requests"])
_PAGE = auth.get_current_page


@router.post("", response_model=ApiResponse[TopUpRequestOut])
def create_topup_request(data: TopUpRequestCreate,
                         page: models.Page = Depends(_PAGE),
                         db: Session = Depends(get_db)):
    req = top_up_request_service.create_request(db, page.id, data)
    system_log("topup_request_created", page_id=str(page.id), request_id=str(req.id),
               sku_type=req.sku_type, sku_ref_id=str(req.sku_ref_id),
               amount_cents=req.amount_paid_cents, method=req.payment_method)
    return ok(TopUpRequestOut.model_validate(req), "Top-up request submitted.")


@router.get("", response_model=ApiResponse)
def list_topup_requests(status: Optional[str] = Query(None),
                        offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200),
                        page: models.Page = Depends(_PAGE),
                        db: Session = Depends(get_db)):
    items, total = top_up_request_service.list_for_page(db, page.id, offset, limit, status)
    out = [TopUpRequestOut.model_validate(r).model_dump() for r in items]
    return paginated(out, total, offset, limit, "Top-up requests retrieved.")


@router.post("/{request_id}/cancel", response_model=ApiResponse[TopUpRequestOut])
def cancel_topup_request(request_id: uuid.UUID,
                         page: models.Page = Depends(_PAGE),
                         db: Session = Depends(get_db)):
    req = top_up_request_service.cancel_own(db, page.id, request_id)
    system_log("topup_request_cancelled", page_id=str(page.id), request_id=str(req.id))
    return ok(TopUpRequestOut.model_validate(req), "Top-up request cancelled.")
