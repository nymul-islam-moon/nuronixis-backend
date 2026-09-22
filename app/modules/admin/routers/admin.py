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
from datetime import datetime, timedelta
from app.shared.system_log import system_log  # SYSTEM_LOG

import io
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, status, Query, UploadFile, File, BackgroundTasks
from fastapi.responses import JSONResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.modules.catalog.services import ingest

from app import models, schemas
from app.constants import UploadJobStatus
from app.core import auth
from app.core.database import get_db
from app.integrations.meta_graph import fetch_meta_page, debug_token as meta_debug_token
from app.modules.auth.services import auth_service
from app.modules.pages.services import page_service
from app.modules.admin.services import activity_log_service
from app.modules.catalog.services import product_service
from app.modules.admin.services import llm_stats_service
from app.modules.admin.services import ttfv_service
from app.core.api_response import ApiResponse, ok, paginated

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
**No Meta credentials required here** — connect Meta separately via `POST /admin/pages/{page_id}/meta`.

**Business profile is NOT set during registration.** Page owner fills business details (address, delivery charges, payment methods, return policy) after their first login via the page panel.

### Field reference

| Field | Required | Description |
|---|---|---|
| `page_username` | ✅ | Login username the page operator will use (must be unique) |
| `page_password` | ✅ | Login password for the page operator |
""",
)
def register_page(data: schemas.PageCreate,
                  admin: models.Admin = Depends(_ADMIN),
                  db: Session = Depends(get_db)):
    try:
        result = page_service.register_page(db, data, admin)
    except Exception as exc:
        system_log("page_register", result="fail", error=str(exc))  # SYSTEM_LOG
        raise
    system_log("page_register", result="success", page_username=data.page_username,  # SYSTEM_LOG
               by_admin=admin.email)
    return ok(result, result.get("message", "Page registered."))


@router.post("/pages/{page_id}/meta", summary="Connect Meta credentials to a page")
def connect_page_meta(page_id: uuid.UUID, data: schemas.PageMetaConnect,
                      admin: models.Admin = Depends(_ADMIN),
                      db: Session = Depends(get_db)):
    """Verify Meta credentials via Graph API, fetch the real Facebook page name + ID,
    subscribe the page to the messages webhook, and mark is_meta_connected=True."""
    try:
        result = page_service.connect_meta(db, page_id, data, admin)
    except Exception as exc:
        system_log("page_meta_connect", result="fail", page_id=str(page_id), error=str(exc))  # SYSTEM_LOG
        raise
    system_log("page_meta_connect", result="success", page_id=str(page_id),  # SYSTEM_LOG
               meta_page_id=result.get("meta_page_id"), by_admin=admin.email)
    return ok(result, result.get("message", "Meta connected."))


@router.get("/pages")
def list_pages(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    from app.modules.billing.services import page_account_service
    pages = page_service.list_pages(db)
    items = []
    for p in pages:
        acc = page_account_service.get_for_page(db, p.id)
        items.append({
            "id": p.id,
            "page_name": p.page_name,
            "page_username": p.page_username,
            "meta_page_id": p.meta_page_id,
            "page_url": p.page_url,
            "is_meta_connected": p.is_meta_connected,
            "llm_enabled": p.llm_enabled,
            "conversation_log_enabled": p.conversation_log_enabled,
            "created_at": p.created_at,
            "subscription_state": acc.subscription_state if acc else None,
            "server_paid_until": acc.server_paid_until if acc else None,
        })
    return paginated(items, len(items), 0, len(items), "Pages retrieved.")


@router.delete("/pages/{page_id}")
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


@router.post("/pages/{page_id}/reset-password")
def admin_reset_page_password(page_id: uuid.UUID,
                              admin: models.Admin = Depends(_ADMIN),
                              db: Session = Depends(get_db)):
    """S2.M2 (pivoted) — admin generates a fresh password for a page,
    invalidates every existing session, and gets the plaintext back ONCE
    for manual delivery."""
    result = page_service.admin_reset_page_password(db, page_id)
    system_log("page_password_reset_admin", page_id=str(page_id),
               page_username=result.get("page_username"),
               new_session_epoch=result.get("session_epoch"),
               by_admin=admin.email)
    return ok(result, result.get("message", "Password reset."))



@router.post("/products/bulk")
def bulk_product_action(payload: schemas.BulkProductAction,
                        admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    """S3.M2 — bulk delete / activate (stock=1) / deactivate (stock=0)
    across N product ids. Same per-id success/failure reporting shape as
    /pages/bulk."""
    result = product_service.bulk_action(db, payload.action, payload.product_ids)
    system_log("admin_products_bulk", action=result["action"],
               succeeded=result["succeeded_count"], failed=result["failed_count"],
               by_admin=admin.email)
    return ok(result, f"{result['succeeded_count']} succeeded, {result['failed_count']} failed.")


@router.get("/pages/{page_id}/verify-meta")
def verify_page_meta(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                    db: Session = Depends(get_db)):
    """Diagnostic — call Meta Graph with this page's stored credentials to check
    whether its connection is still healthy. Used when a customer reports their
    page isn't responding. Read-only, does not update the page row."""
    p = page_service.get_page(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    if not p.is_meta_connected or not p.meta_page_access_token:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Meta not connected yet. Use POST /admin/pages/{id}/meta first.")
    try:
        page_info = fetch_meta_page(p.meta_page_access_token, p.meta_page_id)
        return ok(
            {"page_id": p.id, "meta_page_id": p.meta_page_id,
             "stored_page_name": p.page_name, "page_info": page_info},
            "Meta connection verified.",
        )
    except HTTPException as e:
        return ok(
            {"page_id": p.id, "meta_page_id": p.meta_page_id,
             "stored_page_name": p.page_name, "error": e.detail},
            "Meta connection check failed.",
        )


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
    info = meta_debug_token(p.meta_page_access_token, p.meta_app_id, p.meta_app_secret)
    return ok(info, "Token info retrieved.")


@router.get("/pages/{page_id}")
async def get_page(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    """Full admin snapshot of a page — basics, subscription + bundle pack,
    catalog counts + enrichment cost, order counts, business profile, and
    purchase history. Powers the admin Pages → View Details modal."""
    from datetime import datetime, timezone
    from app.modules.catalog.services import product_service
    from app.modules.billing.services import page_account_service
    from app.modules.billing.repositories import purchase_repo, bundle_pack_repo
    from app.core.settings import settings
    from app.integrations.arq_queue import count_busy_workers_for_page

    p = page_service.get_page(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    products_count = product_service.count_products_for_page(db, p.id)
    live_products_count = product_service.count_live_products_for_page(db, p.id)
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
    worker_weight = None
    if acc and acc.bundle_pack_code:
        current_pack = bundle_pack_repo.get_by_code(db, acc.bundle_pack_code)
        if current_pack:
            bundle_price_bdt = current_pack.price_bdt
            worker_weight = current_pack.worker_weight

    # Worker-allocation redesign — live per-page worker panel. "Allocated"
    # is the plan's fair-share weight (a ceiling under contention, not a
    # fixed reservation); "currently working" is a real, live count from
    # the per-page busy counter each ARQ task maintains (see arq_queue.py).
    worker_panel = {
        "room_configured": settings.server_configured,
        "allocated": worker_weight,
        "currently_working": await count_busy_workers_for_page(str(p.id)),
    }

    orders_q = db.query(models.Order).filter(models.Order.page_id == p.id)
    orders_total = orders_q.count()
    orders_by_status: dict[str, int] = {}
    for status_val, cnt in db.query(models.Order.status, func.count(models.Order.id)).filter(
        models.Order.page_id == p.id
    ).group_by(models.Order.status).all():
        orders_by_status[status_val] = cnt

    bp = p.business_profile

    purchases = purchase_repo.list_for_page(db, p.id, offset=0, limit=100)

    return ok(
        {
            "id": p.id,
            "page_name": p.page_name,
            "page_username": p.page_username,
            "meta_page_id": p.meta_page_id,
            "page_url": p.page_url,
            "is_meta_connected": p.is_meta_connected,
            "llm_enabled": p.llm_enabled,
            "conversation_log_enabled": p.conversation_log_enabled,
            "delete_button_enabled": acc.delete_button_enabled if acc else False,
            "created_at": p.created_at,

            "subscription": {
                "state": acc.subscription_state if acc else None,
                "catalog_status": acc.catalog_status if acc else None,
                "server_paid_until": acc.server_paid_until if acc else None,
                "server_days_left": server_days_left,
                "product_slots_purchased": acc.product_slots_purchased if acc else 0,
                "product_slots_used": acc.product_slots_used if acc else 0,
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
            },

            "business_profile": ({
                "address": bp.business_address,
                "delivery_charge_default": float(bp.delivery_charge_default) if bp.delivery_charge_default is not None else None,
                "delivery_area_overrides": bp.delivery_area_overrides or [],
                "cod_enabled": bp.cod_enabled,
                "business_types": bp.business_types or [],
                "accepted_payment_methods": bp.accepted_payment_methods or [],
                "max_delivery_days": bp.max_delivery_days,
                "return_policy": bp.return_policy,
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


@router.post("/pages/{page_id}/conversation-log/toggle")
def toggle_conversation_log(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                            db: Session = Depends(get_db)):
    """Toggle per-page conversation logging on/off."""
    p = page_service.get_page(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    p.conversation_log_enabled = not p.conversation_log_enabled
    db.commit()
    db.refresh(p)
    status_text = "enabled" if p.conversation_log_enabled else "disabled"
    return ok(
        {"page_id": str(p.id), "conversation_log_enabled": p.conversation_log_enabled},
        f"Conversation logging {status_text} for this page.",
    )


@router.post("/pages/{page_id}/llm/toggle")
def toggle_llm(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
               db: Session = Depends(get_db)):
    """Manual on/off switch for a page's bot replies. Enabling requires Meta
    connected + an active subscription (page_service.toggle_llm enforces
    this); disabling is always allowed and takes effect immediately — the
    next inbound message hits the gate and gets the canned gate reply
    instead of an LLM-generated one."""
    p = page_service.toggle_llm(db, page_id)
    status_text = "enabled" if p.llm_enabled else "disabled"
    system_log("llm_manually_toggled", page_id=str(page_id),
               llm_enabled=p.llm_enabled, by_admin=admin.email)
    return ok(
        {"page_id": str(p.id), "llm_enabled": p.llm_enabled},
        f"CueBee {status_text} for this page.",
    )


@router.get("/pages/{page_id}/conversations")
def list_conversation_logs(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                           db: Session = Depends(get_db)):
    """List all PSIDs that have conversation logs for this page."""
    from app.modules.bot.services import conversation_log_service
    p = page_service.get_page(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    page_username = p.page_username or p.page_name or str(p.id)
    items = conversation_log_service.list_psids(page_username)
    return ok({"items": items, "total": len(items)}, "Conversation logs listed.")


@router.get("/pages/{page_id}/conversations/{psid}")
def get_conversation_log(page_id: uuid.UUID, psid: str,
                         offset: int = 0, limit: int = 200,
                         admin: models.Admin = Depends(_ADMIN),
                         db: Session = Depends(get_db)):
    """Get paginated log entries for a specific customer (by PSID)."""
    from app.modules.bot.services import conversation_log_service
    p = page_service.get_page(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    page_username = p.page_username or p.page_name or str(p.id)
    result = conversation_log_service.get_entries(page_username, psid, offset=offset, limit=limit)
    return ok(result, "Conversation entries retrieved.")


@router.delete("/pages/{page_id}/conversations/{psid}")
def delete_conversation_log(page_id: uuid.UUID, psid: str,
                            admin: models.Admin = Depends(_ADMIN),
                            db: Session = Depends(get_db)):
    """Delete all log entries for a single customer (by PSID)."""
    from app.modules.bot.services import conversation_log_service
    p = page_service.get_page(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    page_username = p.page_username or p.page_name or str(p.id)
    deleted = conversation_log_service.delete_psid_log(page_username, psid)
    return ok({"deleted": deleted, "psid": psid}, "Log deleted." if deleted else "No log found.")


@router.delete("/pages/{page_id}/conversations")
def delete_all_conversation_logs(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                                 db: Session = Depends(get_db)):
    """Delete all conversation logs for a page (bulk clear)."""
    from app.modules.bot.services import conversation_log_service
    p = page_service.get_page(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    page_username = p.page_username or p.page_name or str(p.id)
    count = conversation_log_service.delete_all_logs(page_username)
    return ok({"deleted_count": count}, f"Cleared {count} conversation log(s).")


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
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload job not found")
    skipped_note = job.error if job.error and job.error.startswith("skipped:") else None
    skipped = int(skipped_note.split(":")[1]) if skipped_note else (job.total - job.processed if job.status == UploadJobStatus.DONE else None)
    return ok(
        {
            "id": job.id,
            "page_id": job.page_id,
            "status": job.status,
            "total": job.total,
            "inserted": job.processed,
            "skipped": skipped,
            "error": None if skipped_note else job.error,
        },
        "Upload job retrieved.",
    )


# ==================== TIME-TO-FIRST-VALUE (S3.M6) ====================
@router.get("/metrics/ttfv")
def admin_ttfv(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    """Time-to-first-value — for each page, how long between page.created_at
    and the earliest product row on that page. Returns median/mean +
    per-page breakdown + activation rate."""
    return ok(ttfv_service.compute_ttfv(db), "TTFV computed.")


# ==================== LLM STATS (S3.M4) ====================
@router.get("/llm/stats")
def admin_llm_stats(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    """Aggregate cache stats for both IntentCache (exact + embedding match)
    and UnrecognizedQuery. Row counts, cumulative hit_count, average hits
    per entry, most recent activity."""
    stats = llm_stats_service.get_stats(db)
    return ok(stats, "LLM cache stats retrieved.")


# ==================== ACTIVITY LOG (S2.M4) ====================
@router.get("/activity-log")
def admin_activity_log(
    admin: models.Admin = Depends(_ADMIN),
    kind: Optional[str] = Query(None, description="Exact event kind filter, e.g. admin_login."),
    actor: Optional[str] = Query(None, description="Substring match against email / page_username / page_id / identity."),
    result: Optional[str] = Query(None, description="Filter by result field, e.g. success | fail | issued."),
    start_date: Optional[str] = Query(None, description="ISO date/datetime (inclusive lower bound)."),
    end_date: Optional[str] = Query(None, description="ISO date/datetime (inclusive upper bound)."),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
):
    """Reads system_log JSONL, applies filters, returns newest-first."""
    result_bundle = activity_log_service.list_activity(
        kind=kind, actor=actor, result=result,
        start_date=start_date, end_date=end_date,
        offset=offset, limit=limit,
    )
    return ok(result_bundle, f"Retrieved {len(result_bundle['items'])} activity rows.")


