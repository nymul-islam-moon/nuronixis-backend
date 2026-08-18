"""Admin endpoints for per-page account state + subscription assignment +
cost logs. Purchase creation is now folded into subscription_service (bundle
pack assignment); the legacy 3-SKU record_purchase surface was removed with
S6.C1."""
import uuid
from typing import Optional
from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.schemas_admin import (
    PurchaseOut, PageAccountOut, CostLogOut,
    SubscriptionAssignRequest, SubscriptionAssignResponse,
)
from app.modules.billing.services import (
    page_account_service, invoice_service,
    subscription_service, subscription_lifecycle_service, cost_cap_service,
)
from app.modules.billing.repositories import cost_log_repo, purchase_repo
from app.core.api_response import ApiResponse, ok, paginated
from app.shared.system_log import system_log

router = APIRouter(prefix="/api/admin/pages", tags=["admin:page-accounts"])
_ADMIN = auth.get_current_admin


@router.post("/subscription/lifecycle-sweep", response_model=ApiResponse)
def sweep_subscription_lifecycle(admin: models.Admin = Depends(_ADMIN),
                                 db: Session = Depends(get_db)):
    """S6.M14 / M15 — manual trigger for the daily subscription lifecycle
    sweep. Runs ACTIVE/HALTED → GRACE → hard-delete transitions and returns
    per-transition + wipe counts."""
    summary = subscription_lifecycle_service.sweep_lifecycle(db)
    system_log("subscription_lifecycle_sweep",
               trigger="admin", by_admin=admin.email, **summary)
    return ok(summary, "Subscription lifecycle sweep complete.")


@router.get("/cost-cap", response_model=ApiResponse)
def cost_cap_snapshot(admin: models.Admin = Depends(_ADMIN)):
    """S9.M4 — today's OpenAI USD spend, the daily cap, and whether
    non-critical calls are currently throttled."""
    return ok(cost_cap_service.snapshot(), "Cost cap snapshot.")


@router.get("/subscriptions", response_model=ApiResponse)
def list_page_subscriptions(admin: models.Admin = Depends(_ADMIN),
                            db: Session = Depends(get_db)):
    """S6.M17 — bulk overview: every page + its subscription snapshot in one
    round-trip so the admin subscriptions dashboard doesn't fan out N calls."""
    from app.modules.pages.services import page_service
    pages = page_service.list_pages(db)
    items = []
    for p in pages:
        acc = page_account_service.get_for_page(db, p.id)
        row = {
            "page_id": p.id,
            "page_name": p.page_name,
            "page_username": p.page_username,
            "is_meta_connected": p.is_meta_connected,
            "llm_enabled": p.llm_enabled,
            "subscription_state": "inactive",
            "bundle_pack_code": None,
            "bundle_pack_name": None,
            "messages_remaining": 0,
            "product_slots_remaining": 0,
            "product_slots_purchased": 0,
            "server_paid_until": None,
            "grace_days_remaining": None,
            "catalog_status": "inactive",
        }
        if acc is not None:
            snap = page_account_service.as_out_dict(acc, db)
            row.update({
                "subscription_state": snap["subscription_state"],
                "bundle_pack_code": snap["bundle_pack_code"],
                "bundle_pack_name": snap["bundle_pack_name"],
                "messages_remaining": snap["messages_remaining"],
                "product_slots_remaining": snap["product_slots_remaining"],
                "product_slots_purchased": snap["product_slots_purchased"],
                "server_paid_until": snap["server_paid_until"],
                "grace_days_remaining": snap["grace_days_remaining"],
                "catalog_status": snap["catalog_status"],
            })
        items.append(row)
    return ok({"items": items, "count": len(items)},
              "Page subscription snapshots retrieved.")


@router.get("/{page_id}/account", response_model=ApiResponse[PageAccountOut])
def get_account(page_id: uuid.UUID,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    acc = page_account_service.get_or_ensure(db, page_id)
    return ok(
        PageAccountOut.model_validate(page_account_service.as_out_dict(acc, db)),
        "Page account retrieved.",
    )


@router.post("/{page_id}/subscription", response_model=ApiResponse[SubscriptionAssignResponse])
def assign_subscription(page_id: uuid.UUID, data: SubscriptionAssignRequest,
                        admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    """S6.M10 — attach a BundlePack to a page. Full replace per Appendix F.4:
    server_paid_until = now + duration; messages/slots reset; catalog preserved.
    Returns the new page-account snapshot + purchase audit row + grant totals."""
    result = subscription_service.assign_to_page(db, page_id, data, by_admin_id=admin.id)
    acc = result["page_account"]
    purchase = result["purchase"]
    grant = result["grant"]
    system_log("subscription_assigned", page_id=str(page_id),
               bundle_pack_code=data.bundle_pack_code,
               selected_products=data.selected_products,
               messages_granted=grant["messages_granted"],
               upload_slots_granted=grant["upload_slots_granted"],
               duration_days_granted=grant["duration_days_granted"],
               amount_bdt=(data.amount_paid_bdt if data.amount_paid_bdt is not None else None),
               by_admin=admin.email)
    payload = SubscriptionAssignResponse(
        page_account=PageAccountOut.model_validate(page_account_service.as_out_dict(acc, db)),
        purchase_id=purchase.id,
        messages_granted=grant["messages_granted"],
        upload_slots_granted=grant["upload_slots_granted"],
        duration_days_granted=grant["duration_days_granted"],
        server_paid_until=acc.server_paid_until,
    )
    return ok(payload, "Subscription assigned.")


@router.get("/{page_id}/purchases", response_model=ApiResponse)
def list_purchases(page_id: uuid.UUID,
                   offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=500),
                   admin: models.Admin = Depends(_ADMIN),
                   db: Session = Depends(get_db)):
    items = purchase_repo.list_for_page(db, page_id, offset, limit)
    total = purchase_repo.count_for_page(db, page_id)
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
