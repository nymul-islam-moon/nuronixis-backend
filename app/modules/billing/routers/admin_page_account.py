"""Admin endpoints for per-page account management, purchases, and cost logs.
Master plan section 12."""
import uuid
from typing import Optional
from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.schemas_admin import PurchaseCreate, PurchaseOut, PageAccountOut, CostLogOut
from app.modules.billing.services import page_account_service, purchase_service, invoice_service
from app.modules.billing.repositories import cost_log_repo
from app.core.api_response import ApiResponse, ok, paginated
from app.shared.system_log import system_log

router = APIRouter(prefix="/api/admin/pages", tags=["admin:page-accounts"])
_ADMIN = auth.get_current_admin


@router.post("/server-status/sweep", response_model=ApiResponse)
def sweep_server_statuses(admin: models.Admin = Depends(_ADMIN),
                          db: Session = Depends(get_db)):
    """S6.M1 — manual trigger for the daily server_status sweep. Recomputes
    active | grace | lapsed for every page account and returns a transition
    summary. Same code path as the daily scheduler; useful for testing with
    fixed dates."""
    summary = page_account_service.sweep_server_statuses(db)
    system_log("server_status_sweep", trigger="admin", by_admin=admin.email, **summary)
    return ok(summary, "Server-status sweep complete.")


@router.get("/{page_id}/account", response_model=ApiResponse[PageAccountOut])
def get_account(page_id: uuid.UUID,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    acc = page_account_service.get_or_ensure(db, page_id)
    page_account_service.refresh_status(acc)
    db.commit()
    return ok(PageAccountOut.model_validate(page_account_service.as_out_dict(acc)),
              "Page account retrieved.")


@router.post("/{page_id}/purchases", response_model=ApiResponse[PurchaseOut])
def record_purchase(page_id: uuid.UUID, data: PurchaseCreate,
                    admin: models.Admin = Depends(_ADMIN),
                    db: Session = Depends(get_db)):
    purchase = purchase_service.record_purchase(db, page_id, data)
    system_log("purchase_recorded", page_id=str(page_id),
               sku_type=data.sku_type, sku_ref_id=str(data.sku_ref_id),
               paid_cents=data.amount_paid_cents, method=data.payment_method,
               by_admin=admin.email)
    return ok(PurchaseOut.model_validate(purchase), "Purchase recorded.")


@router.get("/{page_id}/purchases", response_model=ApiResponse)
def list_purchases(page_id: uuid.UUID,
                   offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=500),
                   admin: models.Admin = Depends(_ADMIN),
                   db: Session = Depends(get_db)):
    items, total = purchase_service.list_purchases(db, page_id, offset, limit)
    out = [PurchaseOut.model_validate(p).model_dump() for p in items]
    return paginated(out, total, offset, limit, "Purchases retrieved.")


@router.get("/{page_id}/purchases/{purchase_id}/invoice.pdf")
def download_invoice_pdf(page_id: uuid.UUID, purchase_id: uuid.UUID,
                         admin: models.Admin = Depends(_ADMIN),
                         db: Session = Depends(get_db)):
    """S6.M5 — admin download of a PDF invoice for any page's purchase."""
    pdf_bytes, filename = invoice_service.render_invoice_pdf(db, page_id, purchase_id)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{page_id}/costs", response_model=ApiResponse)
def list_costs(page_id: uuid.UUID,
               offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=500),
               admin: models.Admin = Depends(_ADMIN),
               db: Session = Depends(get_db)):
    items = cost_log_repo.list_for_page(db, page_id, offset, limit)
    total = cost_log_repo.count_for_page(db, page_id)
    out = [CostLogOut.model_validate(c).model_dump() for c in items]
    return paginated(out, total, offset, limit, "Cost logs retrieved.")


@router.get("/{page_id}/costs/summary", response_model=ApiResponse)
def costs_summary(page_id: uuid.UUID,
                  admin: models.Admin = Depends(_ADMIN),
                  db: Session = Depends(get_db)):
    summary = cost_log_repo.sum_for_page(db, page_id)
    return ok(summary, "Cost summary retrieved.")
