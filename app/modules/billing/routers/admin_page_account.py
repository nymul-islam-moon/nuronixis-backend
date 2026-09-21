"""Admin endpoints for per-page account state + subscription assignment +
cost summary. Purchase creation is now folded into subscription_service
(bundle pack assignment); the legacy 3-SKU record_purchase surface was
removed with S6.C1."""
import uuid
from typing import Optional
from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.schemas_admin import (
    PurchaseOut, PageAccountOut,
    SubscriptionAssignRequest, SubscriptionAssignResponse,
    TopupRequest, TopupCostPreview, DeletePermissionRequest,
)
from app.modules.billing.services import (
    page_account_service, invoice_service,
    subscription_service, subscription_lifecycle_service, cost_log_service,
    topup_service, subscription_history_service,
    server_capacity_service, message_cost_service, product_cost_service,
)
from app.modules.billing.repositories import purchase_repo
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
            "catalog_status": "new",
            "product_slots_used": 0,
            "delete_button_enabled": False,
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
                "product_slots_used": acc.product_slots_used,
                "delete_button_enabled": acc.delete_button_enabled,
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


@router.get("/{page_id}/costs/summary", response_model=ApiResponse)
def costs_summary(page_id: uuid.UUID,
                  admin: models.Admin = Depends(_ADMIN),
                  db: Session = Depends(get_db)):
    """Total / max / min / avg product cost for the page's CURRENT
    subscription period — lets admin judge whether the assigned plan price
    is justified by actual LLM spend for that page."""
    summary = cost_log_service.get_current_summary(db, page_id)
    return ok(summary, "Cost summary retrieved.")


# ── Mid-period top-up ─────────────────────────────────────────────────────

@router.get("/{page_id}/topup/cost-preview", response_model=ApiResponse[TopupCostPreview])
def preview_topup_cost(page_id: uuid.UUID,
                       messages: int = Query(0, ge=0),
                       product_slots: int = Query(0, ge=0),
                       admin: models.Admin = Depends(_ADMIN),
                       db: Session = Depends(get_db)):
    """Real cost for a proposed top-up, computed live as the admin types
    quantities — same rates the BundlePack calculator uses, so the admin
    never has to guess what to charge (server storage + LLM enrichment
    cost for product slots, real worst-case LLM cost for messages)."""
    cap = server_capacity_service.get_capacity(db, exclude_page_id=page_id)
    rate = message_cost_service.usd_to_bdt_rate()
    msg_cost = message_cost_service.worst_case_message_cost(usd_to_bdt=rate)
    product_llm_cost = product_cost_service.worst_case_product_llm_cost(usd_to_bdt=rate)
    cost_per_message = msg_cost.total_bdt
    cost_per_product = cap.cost_per_product_bdt + product_llm_cost.total_bdt

    message_cost_bdt = round(messages * cost_per_message, 4)
    product_cost_bdt = round(product_slots * cost_per_product, 4)
    total_cost_bdt = round(message_cost_bdt + product_cost_bdt, 4)

    default_margin = 0.70
    suggested_price = int(total_cost_bdt / (1 - default_margin)) + 1 if total_cost_bdt > 0 else 0

    capacity_blocked = False
    capacity_message = None
    if product_slots > 0:
        if not cap.configured:
            capacity_blocked = True
            capacity_message = "No server configured yet — set up Server Settings first."
        elif product_slots > cap.remaining_product_capacity:
            capacity_blocked = True
            capacity_message = (
                f"Server limit reached — {cap.remaining_product_capacity} product slots left, "
                f"this top-up needs {product_slots}."
            )

    return ok(TopupCostPreview(
        messages=messages,
        product_slots=product_slots,
        cost_per_message_bdt=round(cost_per_message, 4),
        cost_per_product_bdt=round(cost_per_product, 6),
        message_cost_bdt=message_cost_bdt,
        product_cost_bdt=product_cost_bdt,
        total_cost_bdt=total_cost_bdt,
        suggested_price_bdt=suggested_price,
        capacity_blocked=capacity_blocked,
        capacity_message=capacity_message,
    ), "Top-up cost preview computed.")


@router.post("/{page_id}/topup", response_model=ApiResponse)
def apply_topup(page_id: uuid.UUID,
                body: TopupRequest,
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    """Add messages / upload slots to the page's current period.

    This is the Day-22 case: the plan still has days left but the message
    balance ran out, the owner paid over the phone, and the admin credits it
    here. The period's end date is NOT extended.
    """
    result = topup_service.apply_topup(
        db, page_id,
        messages=body.messages,
        product_slots=body.product_slots,
        note=body.note,
        by_admin_id=admin.id,
    )
    system_log("subscription_topup", page_id=str(page_id), by_admin=admin.email,
               messages=body.messages, product_slots=body.product_slots,
               revived=result["revived"])
    acc = result["page_account"]
    return ok({
        "page_id": str(page_id),
        "messages_added": result["messages_added"],
        "product_slots_added": result["product_slots_added"],
        "messages_remaining": acc.messages_remaining,
        "product_slots_purchased": acc.product_slots_purchased,
        "product_slots_used": acc.product_slots_used,
        "subscription_state": acc.subscription_state,
        "server_paid_until": acc.server_paid_until.isoformat() if acc.server_paid_until else None,
        "revived": result["revived"],
    }, "Top-up applied.")


# ── Owner delete permission ───────────────────────────────────────────────

@router.post("/{page_id}/delete-permission", response_model=ApiResponse)
def set_delete_permission(page_id: uuid.UUID,
                          body: DeletePermissionRequest,
                          admin: models.Admin = Depends(_ADMIN),
                          db: Session = Depends(get_db)):
    """Toggle the owner's hard-delete button. Off by default; admin turns it
    on for one delete and back off afterwards."""
    acc = page_account_service.get_or_ensure(db, page_id)
    acc.delete_button_enabled = body.enabled
    db.commit()
    system_log("delete_permission_toggled", page_id=str(page_id),
               by_admin=admin.email, enabled=body.enabled)
    return ok({"page_id": str(page_id), "delete_button_enabled": body.enabled},
              "Delete permission updated.")


# ── Subscription history ──────────────────────────────────────────────────

@router.get("/{page_id}/subscription-history", response_model=ApiResponse)
def get_subscription_history(page_id: uuid.UUID,
                             admin: models.Admin = Depends(_ADMIN),
                             db: Session = Depends(get_db)):
    """Period-grouped history for one page. Same payload shape the merchant
    endpoint returns, so both panels render one shared component."""
    return ok(subscription_history_service.get_history(db, page_id),
              "Subscription history retrieved.")


# ── Expiring soon ─────────────────────────────────────────────────────────

@router.get("/subscriptions/expiring-soon", response_model=ApiResponse)
def list_expiring_soon(days: int = Query(7, ge=1, le=90),
                       admin: models.Admin = Depends(_ADMIN),
                       db: Session = Depends(get_db)):
    """Pages whose subscription lapses within `days` — the admin's call list.
    Nothing automatic happens to these; the admin phones the owner."""
    return ok(subscription_history_service.list_expiring_soon(db, days),
              "Expiring subscriptions retrieved.")


