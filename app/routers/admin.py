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
    customer_service,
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


# ==================== CUSTOMERS ====================
_ADMIN = auth.get_current_admin


@router.get("/customers")
def list_customers(
    counts_only: bool = Query(False, description="Return only total/active/inactive counts instead of full list."),
    search: Optional[str] = Query(None, description="Filter by name, email or phone (case-insensitive)."),
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    if counts_only:
        return ok(customer_service.get_stats(db), "Customer counts retrieved.")

    customers, total = customer_service.list_customers_paginated(db, offset, limit, search)
    items = [_customer_dict(c) for c in customers]
    return paginated(items, total, offset, limit, "Customers retrieved.")


@router.get("/customers/{customer_id}")
def get_customer(customer_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                 db: Session = Depends(get_db)):
    c = customer_service.get_customer(db, customer_id)
    return ok(
        {
            "id": c.id,
            "email": c.email,
            "name": c.name,
            "phone": c.phone,
            "is_active": c.is_active,
            "created_at": c.created_at,
            "pages_count": len(c.pages),
            "pages": [
                {
                    "id": p.id,
                    "page_name": p.page_name,
                    "page_username": p.page_username,
                    "meta_page_id": p.meta_page_id,
                    "is_meta_connected": p.is_meta_connected,
                    "llm_enabled": p.llm_enabled,
                    "created_at": p.created_at,
                }
                for p in c.pages
            ],
        },
        "Customer retrieved.",
    )


def _customer_dict(c) -> dict:
    return {
        "id": c.id,
        "email": c.email,
        "name": c.name,
        "phone": c.phone,
        "is_active": c.is_active,
        "created_at": c.created_at,
        "pages_count": len(c.pages),
        "pages": [
            {
                "id": p.id,
                "page_name": p.page_name,
                "page_username": p.page_username,
                "meta_page_id": p.meta_page_id,
                "is_meta_connected": p.is_meta_connected,
                "llm_enabled": p.llm_enabled,
            }
            for p in c.pages
        ],
    }


@router.post("/customers")
def register_customer(data: schemas.CustomerCreate, admin: models.Admin = Depends(_ADMIN),
                     db: Session = Depends(get_db)):
    c = customer_service.create_customer(db, data)
    system_log("customer_created", customer_id=str(c.id), email=c.email, by_admin=admin.email)  # SYSTEM_LOG
    return ok(_customer_dict(c), "Customer created. Now register pages with Meta credentials.")


@router.post("/customers/{customer_id}/activate")
def activate_customer(customer_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                      db: Session = Depends(get_db)):
    c = customer_service.set_active(db, customer_id, True, admin)
    return ok(_customer_dict(c), "Customer activated.")


@router.post("/customers/{customer_id}/deactivate")
def deactivate_customer(customer_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    c = customer_service.set_active(db, customer_id, False, admin)
    return ok(_customer_dict(c), "Customer deactivated.")


@router.post("/customers/{customer_id}/reset-password")
def reset_customer_password(customer_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                            db: Session = Depends(get_db)):
    """Auto-generates a new password, stores its hash, returns the plaintext once."""
    c, new_password = customer_service.reset_password(db, customer_id, admin)
    return ok({"customer": _customer_dict(c), "new_password": new_password},
              "Password reset. Share the new password with the customer once.")


@router.patch("/customers/{customer_id}")
def update_customer(customer_id: uuid.UUID, data: schemas.CustomerUpdate,
                    admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    c = customer_service.update_customer(db, customer_id, data)
    system_log("customer_updated", customer_id=str(customer_id), by_admin=admin.email)  # SYSTEM_LOG
    return ok(_customer_dict(c), "Customer updated.")


@router.delete("/customers/{customer_id}")
def delete_customer(customer_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                    db: Session = Depends(get_db)):
    customer_service.delete_customer(db, customer_id, admin)
    return ok(None, "Customer deleted.")


# ==================== PAGES ====================
@router.post(
    "/customers/{customer_id}/pages",
    summary="Register a page for a customer",
    description="""
Register a Facebook page for a customer. Creates the Page and seeds its BusinessProfile.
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
def register_page(customer_id: uuid.UUID, data: schemas.PageCreate,
                  admin: models.Admin = Depends(_ADMIN),
                  db: Session = Depends(get_db)):
    try:
        result = page_service.register_page(db, customer_id, data, admin)
    except Exception as exc:
        system_log("page_register", result="fail", customer_id=str(customer_id), error=str(exc))  # SYSTEM_LOG
        raise
    system_log("page_register", result="success", customer_id=str(customer_id),  # SYSTEM_LOG
               page_username=data.page_username, by_admin=admin.email)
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
            "customer_id": str(p.customer_id),
            "customer_name": p.customer.name if p.customer else None,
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
            "customer_id": str(p.customer_id),
            "customer_is_active": p.customer.is_active if p.customer else False,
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
    """Admin uploads a product CSV for the given page. Products are scoped to
    the page (not its owning customer) — two pages of the same customer keep
    separate catalogs.

    Gate G1: Meta must be connected before uploading products."""
    from app.services.ingest import process_upload
    from app.repositories import page_repo

    logger.info(f"[UPLOAD] Starting product upload for page {page_id}")

    page = page_repo.get_by_id(db, page_id)
    if not page:
        logger.error(f"[UPLOAD] Page not found: {page_id}")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    # G1 — Meta connection gate: must connect Meta before uploading
    if not page.is_meta_connected:
        error_msg = "GATE_G1_FAILED: Meta not connected. Must connect Meta before uploading products."
        logger.warning(f"[UPLOAD] {error_msg} page_id={page_id}")
        system_log("upload_failed", page_id=str(page_id), reason="meta_not_connected",
                   detail="Gate G1 failed - Meta connection required")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg)

    logger.info(f"[UPLOAD] ✓ Gate G1 passed (Meta connected) for page {page_id}")

    raw = await file.read()
    try:
        df = pd.read_csv(io.BytesIO(raw))
        logger.info(f"[UPLOAD] CSV parsed successfully for page {page_id}. Rows: {len(df)}")
    except Exception as e:
        error_msg = f"CSV_PARSE_ERROR: Could not parse CSV file: {e}"
        logger.error(f"[UPLOAD] {error_msg} page_id={page_id}")
        system_log("upload_failed", page_id=str(page_id), reason="csv_parse_error", detail=str(e))
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg)

    df = df.dropna(how="all").reset_index(drop=True)
    column_map = {c.strip().lower(): c for c in df.columns}
    missing = [col for col in ingest.REQUIRED_FIELDS if col not in column_map]
    if missing:
        error_msg = f"CSV_VALIDATION_ERROR: Missing required column(s): {', '.join(missing)}"
        logger.warning(f"[UPLOAD] {error_msg} page_id={page_id}")
        system_log("upload_failed", page_id=str(page_id), reason="missing_columns",
                   detail=f"Missing: {missing}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg)

    logger.info(f"[UPLOAD] ✓ CSV columns valid for page {page_id}")

    validation = ingest.validate_rows(df)
    if not validation["valid"]:
        error_msg = f"ROW_VALIDATION_ERROR: {validation['invalid_row_count']} row(s) failed validation"
        logger.warning(f"[UPLOAD] {error_msg} page_id={page_id} total_rows={validation['total_rows']}")
        system_log("upload_failed", page_id=str(page_id), reason="row_validation_failed",
                   detail=f"Invalid rows: {validation['invalid_row_count']}/{validation['total_rows']}")
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content=validation)

    total = len(df)
    logger.info(f"[UPLOAD] ✓ All {total} rows passed validation for page {page_id}")

    # R2 — product slot check. Insert-only counter, deletes never refund.
    from app.repositories import page_account_repo
    from app.services_admin.page_account_service import refresh_status
    acc = page_account_repo.get_or_create(db, page_id)
    refresh_status(acc)
    db.commit()

    logger.info(f"[UPLOAD] Checking Gate R2: server_status={acc.server_status} page_id={page_id}")

    if acc.server_status != "active":
        error_msg = f"GATE_R2_FAILED: Server access not active (status={acc.server_status}). Must buy server tier before uploading."
        logger.warning(f"[UPLOAD] {error_msg} page_id={page_id}")
        system_log("upload_failed", page_id=str(page_id), reason="server_not_active",
                   detail=f"Server status: {acc.server_status}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg)

    logger.info(f"[UPLOAD] ✓ Gate R2 passed (Server active) for page {page_id}")

    remaining = max(0, acc.product_slots_purchased - acc.product_slots_used)
    logger.info(f"[UPLOAD] Checking slots: need={total}, purchased={acc.product_slots_purchased}, "
                f"used={acc.product_slots_used}, remaining={remaining} page_id={page_id}")

    if total > remaining:
        error_msg = (f"INSUFFICIENT_SLOTS: Upload needs {total} product slots but only {remaining} remain "
                     f"({acc.product_slots_used} used of {acc.product_slots_purchased} purchased).")
        logger.warning(f"[UPLOAD] {error_msg} page_id={page_id}")
        system_log("upload_failed", page_id=str(page_id), reason="insufficient_slots",
                   detail=f"Need {total}, have {remaining}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg)

    logger.info(f"[UPLOAD] ✓ Sufficient slots available for page {page_id}")
    # Reserve the slots up front (insert-only accounting).
    acc.product_slots_used += total
    if acc.catalog_status == "new":
        acc.catalog_status = "active"
    db.commit()
    logger.info(f"[UPLOAD] Reserved {total} slots for page {page_id}. "
                f"Slots now: used={acc.product_slots_used}/{acc.product_slots_purchased}")

    job = models.UploadJob(page_id=page_id,
                           status="pending", total=total, processed=0, failed=0)
    db.add(job)
    db.commit()
    db.refresh(job)
    logger.info(f"[UPLOAD] Created UploadJob {job.id} for page {page_id} with {total} rows")

    required_column_map = {col: column_map[col] for col in ingest.REQUIRED_FIELDS}
    if "discount_price" in column_map:
        required_column_map["discount_price"] = column_map["discount_price"]

    logger.info(f"[UPLOAD] Queuing background task process_upload for job {job.id}")
    background_tasks.add_task(process_upload, job.id, page_id,
                              df.to_dict(orient="records"), required_column_map)

    logger.info(f"[UPLOAD] ✓ SUCCESS: Upload initiated for page {page_id}. Job ID: {job.id}")
    system_log("upload_started", page_id=str(page_id), job_id=str(job.id), total_rows=total)

    return ok(
        {"job_id": job.id, "total_rows": total, "page_id": page.id},
        "Upload started. Track progress using the job ID.",
    )


@router.get("/upload-status/{job_id}")
def admin_upload_status(job_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    """Look up any upload job by ID (admin sees across all customers)."""
    from app.repositories import upload_job_repo
    job = upload_job_repo.get_by_id(db, job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload job not found")
    skipped_note = job.error if job.error and job.error.startswith("skipped:") else None
    skipped = int(skipped_note.split(":")[1]) if skipped_note else (job.total - job.processed if job.status == "done" else None)
    return ok(
        {
            "id": job.id,
            "customer_id": job.customer_id,
            "status": job.status,
            "total": job.total,
            "inserted": job.processed,
            "skipped": skipped,
            "error": None if skipped_note else job.error,
        },
        "Upload job retrieved.",
    )

