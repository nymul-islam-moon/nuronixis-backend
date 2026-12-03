"""Admin Routes - /admin/*

Thin controllers — parse the request, delegate to services_admin.*, return the
service result. No db.query() should appear in this file (product moderation
endpoints below are the one legacy exception, kept per the build brief).

Single-operator system: one admin (seeded from `.env`), no roles.
Auth is via the AdminBearer JWT scheme in `app.auth`.
"""
import uuid
import logging

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status, UploadFile, File, BackgroundTasks
from pydantic import BaseModel
from sqlalchemy.orm import Session


from app import models, schemas
from app.core import auth
from app.core.database import get_db
from app.integrations.meta_graph import debug_token as meta_debug_token
from app.modules.customers.services import order_stats
from app.modules.pages.services import bot_switch_service, meta_data_check_service, page_service
from app.modules.catalog.services import product_service
from app.modules.admin.services import ttfv_service
from app.core.api_response import ok, paginated
from app.core import list_cache
from app.core.list_query import ListParams, list_params

_FIRST_PAGE = ListParams(offset=0, limit=0, q="", sort=None, order="desc")     # a view with no paging of its own

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin", tags=["admin"])


# ==================== AUTH ====================
@router.get("/me")
def admin_me(admin: models.Admin = Depends(auth.get_current_admin)):
    return ok({"id": str(admin.id), "email": admin.email, "full_name": admin.full_name}, "Admin profile retrieved.")


# ==================== PAGES ====================
_ADMIN = auth.get_current_admin

@router.post(
    "/pages",
    summary="Register a new page",
    description="""
Register a Facebook page. Creates the Page and seeds its BusinessProfile.
**No Meta credentials here** — the page owner connects their Facebook Page from their dashboard (Facebook Login for Business).

**Business profile is NOT set during registration.** Page owner fills business details (address, delivery charges, payment methods) after their first login via the page panel.

### Field reference

| Field | Required | Description |
|---|---|---|
| `page_username` | ✅ | Login username the page operator will use (must be unique) |
| `page_password` | optional | Login password for the page operator. Leave it out and one is generated and returned once as `generated_password` |
""",
)
def register_page(data: schemas.PageCreate,
                  admin: models.Admin = Depends(_ADMIN),
                  db: Session = Depends(get_db)):
    from app.modules.admin.services import manager_service
    manager = manager_service.require_active_manager(db, data.manager_id)
    result = page_service.register_page(db, data, admin, manager_id=manager.id)
    return ok(result, result.get("message", "Page registered."))


@router.post("/pages/{page_id}/meta/disconnect", summary="Disconnect a page from Meta")
def disconnect_page_meta(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                         db: Session = Depends(get_db)):
    """Unsubscribe the page from the webhook (best effort) and erase its stored
    Meta credentials. The bot stops answering the page immediately."""
    result = page_service.disconnect_meta(db, page_id, admin)
    return ok(result, result.get("message", "Meta disconnected."))


@router.get("/pages")
def list_pages(params: ListParams = Depends(list_params),
               meta: Optional[bool] = Query(None, description="true = Meta connected, false = pending"),
               manager_id: Optional[uuid.UUID] = Query(None),
               admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    """One page of Pages: ?offset&limit&q&sort&order&meta&manager_id (sort: created_at, page_name,
    page_username, is_meta_connected)."""
    from app.modules.billing.services import page_account_service
    from app.modules.admin.services import manager_service
    pages, total = page_service.list_pages_page(db, params, manager_id=manager_id, meta=meta)
    manager_names = manager_service.names(db, [p.manager_id for p in pages])
    accounts = page_account_service.get_for_pages(db, [p.id for p in pages])
    items = []
    for p in pages:
        acc = accounts.get(p.id)
        items.append({
            "id": p.id,
            "page_name": p.page_name,
            "profile_picture_url": page_service.profile_picture_url(p),
            "page_username": p.page_username,
            "meta_page_id": p.meta_page_id,
            "page_url": p.page_url,
            "is_meta_connected": p.is_meta_connected,
            "llm_enabled": p.llm_enabled,
            **{f"bot_{k}": v for k, v in bot_switch_service.state(p, "admin").items()},
            "manager_id": str(p.manager_id) if p.manager_id else None,
            "manager_name": manager_names.get(p.manager_id) if p.manager_id else None,
            "created_at": p.created_at,
            "orders_completed": p.orders_completed or 0,
            "sales_completed": float(p.sales_completed or 0),
            "customers_completed": p.customers_completed or 0,
            "subscription_state": acc.subscription_state if acc else None,
            "server_paid_until": acc.server_paid_until if acc else None,
        })
    return paginated(items, total, params.offset, params.limit, "Pages retrieved.")


@router.get("/pages/stats", summary="Page counts for the dashboard")
def page_stats(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    data = list_cache.get_or_build("admin-page-stats", "admin", "admin", _FIRST_PAGE,
                                   lambda: page_service.page_stats(db), ttl=30)
    return ok(data, "Page stats retrieved.")


@router.get("/pages/options", summary="Searchable Page picker (id + name)")
def page_options(params: ListParams = Depends(list_params),
                 admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    def build() -> dict:
        rows, total = page_service.page_options(db, params)
        items = [{"id": r.id, "page_name": r.page_name, "page_username": r.page_username} for r in rows]
        return paginated(items, total, params.offset, params.limit, "Pages retrieved.").data

    # The picker opens on its first 20 pages with nothing typed: served from Redis for a short while.
    return ok(list_cache.get_or_build("admin-page-options", "admin", "admin", params, build, ttl=60), "Pages retrieved.")


@router.delete("/pages/{page_id:uuid}")
def delete_page(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    result = page_service.delete_page(db, page_id, admin)
    return ok(result.get("cascade"), result.get("message", "Page deleted."))


@router.get("/pages/{page_id}/webhook-health")
def page_webhook_health(page_id: uuid.UUID,
                        admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    """S4.M2 — is the page currently subscribed to Meta's 'messages' webhook?
    Returns status in {healthy, missing_messages_field, not_subscribed,
    not_connected, error} + the raw subscribed_apps list for inspection."""
    return ok(page_service.webhook_health(db, page_id), "Webhook health checked.")


@router.get("/pages/{page_id}/meta-data")
def page_meta_data(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    """What Meta itself says about the Page, read live: Page, token, webhook subscription, Messenger settings."""
    return ok(meta_data_check_service.check(db, page_id), "Meta data read.")


@router.post("/pages/{page_id}/meta-data/refresh-subscription")
def page_meta_data_refresh(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    """Subscribe the Page to the webhook events again (real Meta call), then read everything back."""
    return ok(meta_data_check_service.refresh_subscription(db, page_id), "Subscription refreshed.")


@router.post("/pages/{page_id}/reset-password")
def admin_reset_page_password(page_id: uuid.UUID,
                              admin: models.Admin = Depends(_ADMIN),
                              db: Session = Depends(get_db)):
    """S2.M2 (pivoted) — admin generates a fresh password for a page,
    invalidates every existing session, and gets the plaintext back ONCE
    for manual delivery."""
    result = page_service.admin_reset_page_password(db, page_id)
    return ok(result, result.get("message", "Password reset."))



@router.post("/products/bulk")
def bulk_product_action(payload: schemas.BulkProductAction,
                        admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    """S3.M2 — bulk delete / activate (stock=1) / deactivate (stock=0)
    across N product ids. Same per-id success/failure reporting shape as
    /pages/bulk."""
    result = product_service.bulk_action(db, payload.action, payload.product_ids)
    # Bulk delete / activate / deactivate can span pages — drop all cached
    # search results so none of them quote removed or restocked items.
    from app.modules.catalog.services.search import search_cache
    search_cache.clear_all()
    return ok(result, f"{result['succeeded_count']} succeeded, {result['failed_count']} failed.")


@router.get("/pages/{page_id}/token-info")
def page_token_info(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                    db: Session = Depends(get_db)):
    """Read-only: inspect the stored Meta access token via Meta's debug_token API.
    Returns token type, validity, and whether it is permanent (never-expiring)."""
    p = page_service.get_page(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    if not p.is_meta_connected or not p.meta_page_access_token:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Meta not connected yet.")
    from app.core.settings import settings
    # One Nuronixis app for every page: app-level creds (OAuth pages have no per-page app id/secret).
    info = meta_debug_token(p.meta_page_access_token, settings.META_APP_ID, settings.META_APP_SECRET)
    return ok(info, "Token info retrieved.")


@router.get("/pages/{page_id:uuid}")
async def get_page(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    """Full admin snapshot of a page — basics, subscription + bundle pack,
    catalog counts + enrichment cost, order counts, business profile, and
    purchase history. Powers the admin Pages → View Details modal."""
    from datetime import datetime
    from app.modules.catalog.services import product_service
    from app.modules.billing.services import page_account_service
    from app.modules.billing.services import bundle_pack_service, purchase_service
    from app.core.settings import settings
    from app.integrations.arq_queue import count_busy_workers_for_page

    p = page_service.get_page(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    products_count = product_service.count_product_groups(db, p.id)            # a product with its variants once
    live_products_count = product_service.count_product_groups(db, p.id, live_only=True)
    cost_usd, cost_bdt = product_service.cost_totals_for_page(db, p.id)

    acc = page_account_service.get_for_page(db, p.id)
    server_days_left = None
    if acc and acc.server_paid_until:
        delta = acc.server_paid_until - datetime.utcnow()
        server_days_left = max(0, delta.days)

    # Phase 4 — current bundle pack's price, for the "paid vs actual cost"
    # summary on the Page Details subscription section. Looked up by code
    # since PageAccount only stores a denormalized code/name snapshot.
    bundle_price_bdt = None
    if acc and acc.bundle_pack_code:
        current_pack = bundle_pack_service.get_pack_by_code(db, acc.bundle_pack_code)
        if current_pack:
            bundle_price_bdt = current_pack.price_bdt

    # Live per-page worker panel: jobs running for this page right now, out
    # of the one shared pool (N49 — no per-plan allocation).
    worker_panel = {
        "room_configured": settings.server_configured,
        "total_workers": settings.total_workers,
        "currently_working": await count_busy_workers_for_page(str(p.id)),
    }

    orders_by_status = order_stats.status_counts(db, p.id)
    orders_total = sum(orders_by_status.values())

    bp = p.business_profile

    purchases = purchase_service.list_for_page(db, p.id, offset=0, limit=100)

    return ok(
        {
            "id": p.id,
            "page_name": p.page_name,
            "profile_picture_url": page_service.profile_picture_url(p),
            "page_username": p.page_username,
            "meta_page_id": p.meta_page_id,
            "page_url": p.page_url,
            "manager_id": str(p.manager_id) if p.manager_id else None,
            "is_meta_connected": p.is_meta_connected,
            "meta_business": {
                "id": p.meta_business_id,
                "name": p.meta_business_name,
                "verification_status": p.meta_business_verification_status,
                "primary_page_id": p.meta_business_primary_page_id,
            } if p.meta_business_id else None,
            "llm_enabled": p.llm_enabled,
            **{f"bot_{k}": v for k, v in bot_switch_service.state(p, "admin").items()},
            "delete_button_enabled": acc.delete_button_enabled if acc else False,
            "created_at": p.created_at,

            "subscription": {
                "state": acc.subscription_state if acc else None,
                "catalog_status": acc.catalog_status if acc else None,
                "server_paid_until": acc.server_paid_until if acc else None,
                "server_days_left": server_days_left,
                "product_slots_purchased": acc.product_slots_purchased if acc else 0,
                "product_slots_used": page_account_service.product_slots_used(db, p.id) if acc else 0,
                "messages_remaining": acc.messages_remaining if acc else None,
                "messages_depleted_at": acc.messages_depleted_at if acc else None,
                "selected_products": acc.selected_products if acc else None,
                "grace_started_at": acc.grace_started_at if acc else None,
                "bundle_pack": {
                    "code": acc.bundle_pack_code,
                    "name": acc.bundle_pack_name,
                    "messages_total": acc.messages_total_granted,
                    "price_bdt": bundle_price_bdt,
                } if (acc and acc.bundle_pack_code) else None,
            },

            "worker_panel": worker_panel,

            "catalog": {
                "products_count": products_count,
                "live_products_count": live_products_count,
                "enrichment_cost_usd": cost_usd,
                "enrichment_cost_bdt": cost_bdt,
            },

            "orders": {
                "total": orders_total,
                "by_status": orders_by_status,
                "completed": p.orders_completed or 0,           # confirmed over the Page's whole life
                "sales_completed": float(p.sales_completed or 0),
                "customers_completed": p.customers_completed or 0,
            },

            "business_profile": ({
                "address": bp.business_address,
                "delivery_charge_default": float(bp.delivery_charge_default) if bp.delivery_charge_default is not None else None,
                "delivery_area_overrides": bp.delivery_area_overrides or [],
                "cod_enabled": bp.cod_enabled,
                "business_types": bp.business_types or [],
                "accepted_payment_methods": bp.accepted_payment_methods or [],
                "max_delivery_days": bp.max_delivery_days,
            }) if bp else None,

            "purchases": [
                {
                    "id": pu.id,
                    "sku_type": pu.sku_type,
                    "amount_paid_bdt": pu.amount_paid_cents / 100 if pu.amount_paid_cents else 0,
                    "payment_method": pu.payment_method,
                    "payment_ref": pu.payment_ref,
                    "granted_product_slots": pu.granted_product_slots,
                    "granted_messages": pu.granted_messages,
                    "granted_server_days": pu.granted_server_days,
                    "created_at": pu.created_at,
                }
                for pu in purchases
            ],

            # ---- flat fields kept for backwards compatibility with the list-refresh use case
            "subscription_state": acc.subscription_state if acc else None,
            "products_count": products_count,
            "live_products_count": live_products_count,
            "enrichment_cost_usd": cost_usd,
            "enrichment_cost_bdt": cost_bdt,
            "messages_remaining": acc.messages_remaining if acc else None,
        },
        "Page retrieved.",
    )


# ==================== PRODUCT UPLOAD (admin uploads on behalf of a customer) ====================
@router.post("/pages/{page_id}/products/upload")
async def admin_upload_products(
    page_id: uuid.UUID,
    file: UploadFile = File(...),
    background_tasks: BackgroundTasks = None,
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    """REMOVED: Admin CSV product upload.

    This endpoint has been removed. Use the new product upload workflow instead:
    - Page owners: POST /page/uploads to submit products
    - Admins: GET /admin/product-uploads/pending to review & approve
    """
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Admin product upload has been removed. Use the new workflow: Page owners submit via POST /page/uploads, admins review at GET /admin/product-uploads/pending"
    )


# ==================== LLM ====================
# Manual LLM toggle removed — LLM state is now 100% derived from the
# subscription lifecycle. Assigning a subscription enables it; expiry,
# depletion, or hard-delete disable it. See:
#   - subscription_service.assign_to_page (auto-enable)
#   - page_account_repo.decrement_message (auto-disable on halted)
#   - messenger._llm_gate_check (auto-disable on inline grace flip)
#   - subscription_lifecycle_service.sweep_lifecycle (auto-disable on sweep)


class BotOff(BaseModel):
    off: bool


@router.put("/pages/{page_id}/bot")
def set_page_bot(page_id: uuid.UUID, body: BotOff, admin: models.Admin = Depends(_ADMIN),
                 db: Session = Depends(get_db)):
    """The admin's own entry in the bot off-list. Turning it off silences the bot for every customer of the
    page (nothing is sent); turning it on removes only the admin's entry — a manager's or the owner's stays."""
    p = (bot_switch_service.turn_off if body.off else bot_switch_service.turn_on)(db, page_id, "admin")
    return ok({"page_id": str(p.id), **bot_switch_service.state(p, "admin")},
              "The bot is off for this page." if body.off else "The admin's switch is on.")


@router.get("/upload-status/{job_id}")
def admin_upload_status(job_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    """REMOVED: Check legacy CSV upload job status.

    This endpoint has been removed. Use the new product upload workflow instead:
    - GET /admin/product-uploads/pending to see pending uploads for review
    - POST /admin/product-uploads/{id}/approve to approve uploads
    """
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Upload job status checking has been removed. Use the new workflow: GET /admin/product-uploads/pending to review pending submissions"
    )


# ==================== TIME-TO-FIRST-VALUE (S3.M6) ====================
@router.get("/metrics/ttfv")
def admin_ttfv(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    """Time-to-first-value — for each page, how long between page.created_at
    and the earliest product row on that page. Returns median/mean +
    per-page breakdown + activation rate."""
    return ok(ttfv_service.compute_ttfv(db), "TTFV computed.")



