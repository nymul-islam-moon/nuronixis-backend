"""Page-owner endpoints for reading own purchases + downloading invoices (S6.M5).

Purchase creation is admin-only (via admin_page_account.record_purchase or via
the top-up-request approval flow). Page owners can list what they own and
download PDF invoices for those purchases.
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
from app.modules.billing.services import purchase_service, invoice_service


router = APIRouter(prefix="/api/page/purchases", tags=["page:purchases"])
_PAGE = auth.get_current_page


@router.get("", response_model=ApiResponse)
def list_my_purchases(offset: int = Query(0, ge=0),
                      limit: int = Query(50, ge=1, le=200),
                      page: models.Page = Depends(_PAGE),
                      db: Session = Depends(get_db)):
    items, total = purchase_service.list_purchases(db, page.id, offset, limit)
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
