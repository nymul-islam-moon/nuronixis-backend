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
from sqlalchemy.orm import Session

from app.modules.catalog.services import ingest

from app import models, schemas
from app.core import auth
from app.core.database import get_db
from app.integrations.meta_graph import fetch_meta_page, debug_token as meta_debug_token
from app.modules.auth.services import auth_service
from app.modules.pages.services import page_service
from app.modules.admin.services import activity_log_service
from app.modules.catalog.services import product_service
from app.modules.customers.services import customer_service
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
    pages = page_service.list_pages(db)
    items = [
        {
            "id": p.id,
            "page_name": p.page_name,
            "page_username": p.page_username,
            "meta_page_id": p.meta_page_id,
            "is_meta_connected": p.is_meta_connected,
            "llm_enabled": p.llm_enabled,
            "created_at": p.created_at,
        }
        for p in pages
    ]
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


@router.get("/skus/price-history")
def sku_price_history(
    sku_type: Optional[str] = Query(None, description="Filter: server_tier | product_pack | message_pack"),
    sku_id: Optional[uuid.UUID] = Query(None, description="Filter to a single SKU id"),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    """S5.M2 — insert-only audit trail of SKU price_cents changes across
    server tiers / product packs / message packs. Newest first."""
    from app.modules.billing.services import sku_price_history_service
    rows, total = sku_price_history_service.list_history(
        db, sku_type=sku_type, sku_id=sku_id, offset=offset, limit=limit,
    )
    items = [{
        "id": str(r.id),
        "sku_type": r.sku_type,
        "sku_id": str(r.sku_id),
        "sku_code": r.sku_code,
        "old_price_cents": r.old_price_cents,
        "new_price_cents": r.new_price_cents,
        "delta_cents": r.new_price_cents - r.old_price_cents,
        "changed_by_admin_id": str(r.changed_by_admin_id) if r.changed_by_admin_id else None,
        "changed_at": r.changed_at.isoformat() + "Z" if r.changed_at else None,
    } for r in rows]
    return ok({"items": items, "total": total, "offset": offset, "limit": limit},
              f"Retrieved {len(items)} price-change entries.")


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


@router.post("/pages/bulk")
def bulk_page_action(payload: schemas.BulkPageAction,
                     admin: models.Admin = Depends(_ADMIN),
                     db: Session = Depends(get_db)):
    """S3.M1 — one action across N pages. Reports per-id success/failure so
    the UI can render partial results."""
    result = page_service.bulk_action(db, payload.action, payload.page_ids, admin)
    system_log("admin_pages_bulk", action=result["action"],
               succeeded=result["succeeded_count"], failed=result["failed_count"],
               by_admin=admin.email)
    return ok(result, f"{result['succeeded_count']} succeeded, {result['failed_count']} failed.")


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
def get_page(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    from app.modules.catalog.services import product_service
    p = page_service.get_page(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    products_count = product_service.count_products_for_page(db, p.id)
    return ok(
        {
            "id": p.id,
            "page_name": p.page_name,
            "page_username": p.page_username,
            "meta_page_id": p.meta_page_id,
            "is_meta_connected": p.is_meta_connected,
            "llm_enabled": p.llm_enabled,
            "products_count": products_count,
            "created_at": p.created_at,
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
@router.post("/pages/{page_id}/llm/toggle")
def toggle_page_llm(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                    db: Session = Depends(get_db)):
    """Toggle LLM on/off for a page.

    Admin can enable or disable LLM for this page.
    """
    page = page_service.toggle_llm(db, page_id)

    status_text = "enabled" if page.llm_enabled else "disabled"
    return ok(
        {"page_id": str(page.id), "llm_enabled": page.llm_enabled},
        f"LLM {status_text} for this page."
    )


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
    skipped = int(skipped_note.split(":")[1]) if skipped_note else (job.total - job.processed if job.status == "done" else None)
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


# ==================== CUSTOMER SEARCH (S3.M3) ====================
@router.get("/customers/search")
def admin_customer_search(
    q: str = Query(..., min_length=1, description="Substring — PSID / name / phone / address."),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    """Admin-only: search across every page's CustomerProfile rows."""
    result = customer_service.search_customers_across_pages(db, q, offset, limit)
    return ok(result, f"Found {result['total']} match(es).")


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


