"""Page-owner endpoints for reading own purchases + downloading invoices (S6.M5).

Purchase creation is admin-only via the subscription-assignment flow
(POST /api/admin/pages/{id}/subscription — S6.M10). Page owners can list
what they own and download PDF invoices.
"""
import uuid
from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.core.list_query import ListParams, list_params
from app.core.api_response import ApiResponse, paginated
from app.schemas_admin import PurchaseOut
from app.modules.billing.repositories import purchase_repo
from app.modules.billing.services import invoice_service
from app.modules.pages.services import page_service


router = APIRouter(prefix="/api/page/purchases", tags=["page:purchases"])
_PAGE = auth.get_current_page


@router.get("", response_model=ApiResponse)
def list_my_purchases(params: ListParams = Depends(list_params),
                      page: models.Page = Depends(_PAGE),
                      db: Session = Depends(get_db)):
    """One page of the owner's purchases: ?offset&limit&q&sort&order (sort: created_at, amount)."""
    page_service.get_page_or_404(db, page.id)
    items, total = purchase_repo.list_page_rows(db, page.id, params)
    out = [PurchaseOut.model_validate(p).model_dump() for p in items]
    return paginated(out, total, params.offset, params.limit, "Purchases retrieved.")


@router.get("/{purchase_id}/invoice.pdf")
def download_my_invoice(purchase_id: uuid.UUID,
                        page: models.Page = Depends(_PAGE),
                        db: Session = Depends(get_db)):
    pdf_bytes, filename = invoice_service.render_invoice_pdf(db, page.id, purchase_id)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
