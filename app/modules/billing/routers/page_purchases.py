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
from app.core.api_response import ApiResponse, paginated
from app.schemas_admin import PurchaseOut
from app.modules.billing.repositories import purchase_repo
from app.modules.billing.services import invoice_service
from app.modules.pages.services import page_service


router = APIRouter(prefix="/api/page/purchases", tags=["page:purchases"])
_PAGE = auth.get_current_page


@router.get("", response_model=ApiResponse)
def list_my_purchases(offset: int = Query(0, ge=0),
                      limit: int = Query(50, ge=1, le=200),
                      page: models.Page = Depends(_PAGE),
                      db: Session = Depends(get_db)):
    page_service.get_page_or_404(db, page.id)
    items = purchase_repo.list_for_page(db, page.id, offset, limit)
    total = purchase_repo.count_for_page(db, page.id)
    out = [PurchaseOut.model_validate(p).model_dump() for p in items]
    return paginated(out, total, offset, limit, "Purchases retrieved.")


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
