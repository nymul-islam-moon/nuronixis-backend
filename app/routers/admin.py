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
from app.system_log import system_log  # SYSTEM_LOG

import io
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, status, Query, UploadFile, File, BackgroundTasks
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.services import ingest

from app import auth, models, schemas
from app.database import get_db
from app.meta_utils import fetch_meta_page, debug_token as meta_debug_token
from app.services_admin import (
    auth_service,
    page_service,
)
from app.api_response import ApiResponse, ok, paginated

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])



# ==================== AUTH ====================
@router.post("/login")
def admin_login(credentials: schemas.AdminLogin, db: Session = Depends(get_db)):
    try:
        admin = auth_service.admin_login(db, credentials.email, credentials.password)
    except Exception as exc:
        system_log("admin_login", result="fail", email=credentials.email, error=str(exc))  # SYSTEM_LOG
        raise
    token = auth.create_access_token({"email": admin.email, "type": "admin"})
    system_log("admin_login", result="success", email=admin.email)  # SYSTEM_LOG
    return ok({"access_token": token, "token_type": "bearer"}, "Login successful.")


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
**No Meta credentials are required here** — connect Meta separately via `POST /admin/pages/{page_id}/meta`.

### Field reference

| Field | Required | Description |
|---|---|---|
| `page_username` | ✅ | Login username the page operator will use (must be unique) |
| `page_password` | ✅ | Login password for the page operator |
| `business_address` | — | Physical address shown to customers |
| `delivery_charge_default` | — | Default delivery fee (BDT) |
| `delivery_area_overrides` | — | Per-area delivery charges `[{"area":"Dhaka","charge":60}]` |
| `max_delivery_days` | — | Max delivery time in days |
| `return_policy` | — | Free-text return/refund policy |
| `cod_enabled` | — | Whether Cash on Delivery is accepted |
| `accepted_payment_methods` | — | `[{"method":"bkash","number":"017..."}]` |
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
    from app.repositories import page_repo
    pages = page_repo.list_all(db)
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


@router.get("/pages/{page_id}/verify-meta")
def verify_page_meta(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                    db: Session = Depends(get_db)):
    """Diagnostic — call Meta Graph with this page's stored credentials to check
    whether its connection is still healthy. Used when a customer reports their
    page isn't responding. Read-only, does not update the page row."""
    from app.repositories import page_repo
    p = page_repo.get_by_id(db, page_id)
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
    from app.repositories import page_repo
    p = page_repo.get_by_id(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    if not p.is_meta_connected or not p.meta_page_access_token:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Meta not connected yet.")
    info = meta_debug_token(p.meta_page_access_token, p.meta_app_id, p.meta_app_secret)
    return ok(info, "Token info retrieved.")


@router.get("/pages/{page_id}")
def get_page(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    from app.repositories import page_repo, product_repo
    p = page_repo.get_by_id(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    products_count = product_repo.count_for_page(db, p.id)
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
@router.get("/products/upload-template")
def admin_product_upload_template(admin: models.Admin = Depends(_ADMIN)):
    """Returns the CSV column contract for admin product uploads: which columns
    are required, which are optional, and how extras are handled. Use this to
    build/validate a CSV before calling POST /admin/pages/{page_id}/products/upload."""
    return ok(
        {
            "description": "Required columns for admin product CSV upload",
            "required_columns": list(ingest.REQUIRED_FIELDS),
            "optional_columns": ["discount_price"],
            "extra_columns": "Any additional columns will be stored in 'attributes' as-is",
            "example": {
                "product_name": "Samsung Galaxy A12",
                "category": "Smartphones",
                "price": "12000",
                "stock": "50",
                "description": "6.5 inch display, 48MP camera, 5000mAh battery",
                "post_link": "https://facebook.com/post/123456",
                "discount_price": "10999",
            },
        },
        "Product upload template retrieved.",
    )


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

