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

from app import ingest

from app import auth, models, schemas
from app.database import get_db
from app.meta_utils import fetch_meta_page, debug_token as meta_debug_token
from app.schemas_admin import (
    PlanCreate, PlanUpdate, PlanOut,
    SubscriptionCreate, SubscriptionOut,
    SubscriptionDaysAdjust, SubscriptionPaymentUpdate,
)
from app.services_admin import (
    auth_service,
    customer_service,
    page_service,
    plan_service,
    subscription_service,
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
                    "is_active": p.is_active,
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
                "is_active": p.is_active,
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
| `page_username` | ✅ | Login username the page operator will use |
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
            "is_active": p.is_active,
            "created_at": p.created_at,
        }
        for p in pages
    ]
    return paginated(items, len(items), 0, len(items), "Pages retrieved.")


@router.post("/pages/{page_id}/activate")
def activate_page(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                  db: Session = Depends(get_db)):
    p = page_service.set_page_active(db, page_id, True, admin)
    return ok({"page_id": p.id, "is_active": p.is_active, "llm_enabled": p.llm_enabled}, "Page activated.")


@router.post("/pages/{page_id}/deactivate")
def deactivate_page(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                    db: Session = Depends(get_db)):
    p = page_service.set_page_active(db, page_id, False, admin)
    return ok({"page_id": p.id, "is_active": p.is_active, "llm_enabled": p.llm_enabled}, "Page deactivated.")


@router.post("/pages/{page_id}/subscriptions", response_model=ApiResponse[SubscriptionOut])
def create_page_subscription(page_id: uuid.UUID, data: SubscriptionCreate,
                             admin: models.Admin = Depends(_ADMIN),
                             db: Session = Depends(get_db)):
    """Create a subscription for a page. Payment is recorded inline.
    The subscription queues to start at next midnight; LLM activates automatically then."""
    sub = subscription_service.create_subscription(db, page_id, data, admin)
    system_log("subscription_created", page_id=str(page_id), subscription_id=str(sub.id),  # SYSTEM_LOG
               plan_id=str(sub.plan_id), paid_cents=sub.amount_paid_cents,
               method=sub.payment_method, starts_at=str(sub.starts_at), by_admin=admin.email)
    import os
    msg = "Subscription active." if os.getenv("APP_ENV") == "development" else "Subscription created. LLM will activate at midnight."
    return ok(SubscriptionOut.model_validate(sub), msg)


@router.get("/pages/{page_id}/subscriptions")
def list_page_subscriptions(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                            db: Session = Depends(get_db)):
    """List all subscriptions for a page, ordered by starts_at ascending (queue order)."""
    from app.repositories import subscription_repo as _sr
    items = _sr.list_by_page(db, page_id)
    subs = [SubscriptionOut.model_validate(s).model_dump() for s in items]
    return paginated(subs, len(subs), 0, len(subs), "Subscriptions retrieved.")


@router.post("/pages/{page_id}/llm/on")
def turn_llm_on(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    """Turn LLM on for a page. Requires an active subscription with remaining days."""
    try:
        p = subscription_service.toggle_llm_on(db, page_id, admin)
    except Exception as exc:
        system_log("llm_on", result="fail", page_id=str(page_id), error=str(exc))  # SYSTEM_LOG
        raise
    system_log("llm_on", result="success", page_id=str(page_id), by_admin=admin.email)  # SYSTEM_LOG
    return ok({"page_id": p.id, "llm_enabled": p.llm_enabled}, "LLM enabled.")


@router.post("/pages/{page_id}/llm/off")
def turn_llm_off(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                 db: Session = Depends(get_db)):
    """Turn LLM off. Day count pauses — remaining days will not decrement while off."""
    p = subscription_service.toggle_llm_off(db, page_id, admin)
    system_log("llm_off", page_id=str(page_id), by_admin=admin.email)  # SYSTEM_LOG
    return ok({"page_id": p.id, "llm_enabled": p.llm_enabled},
              "LLM disabled. Day count paused — remaining days will not decrement.")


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
    from app.repositories import page_repo
    p = page_repo.get_by_id(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    from app.repositories import subscription_repo as _sr
    active_sub = _sr.active_for_page(db, p.id)
    products_count = db.query(models.Product).filter(models.Product.customer_id == p.customer_id).count()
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
            "llm_remaining_days": active_sub.remaining_days if active_sub else None,
            "is_active": p.is_active,
            "products_count": products_count,
            "created_at": p.created_at,
        },
        "Page retrieved.",
    )


# ==================== PLANS ====================
@router.get("/plans", response_model=ApiResponse)
def list_plans(
    only_active: bool = Query(False),
    search: Optional[str] = Query(None, description="Filter by plan name (case-insensitive)."),
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    plans, total = plan_service.list_plans_paginated(db, offset, limit, search, only_active)
    items = [PlanOut.model_validate(p).model_dump() for p in plans]
    return paginated(items, total, offset, limit, "Plans retrieved.")


@router.post("/plans", response_model=ApiResponse[PlanOut])
def create_plan(data: PlanCreate, admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    plan = plan_service.create_plan(db, data)
    system_log("plan_created", plan_id=str(plan.id), display_name=plan.display_name,  # SYSTEM_LOG
               duration_days=plan.duration_days, price_cents=plan.price_cents, by_admin=admin.email)
    return ok(PlanOut.model_validate(plan), "Plan created.")


@router.get("/plans/{plan_id}", response_model=ApiResponse[PlanOut])
def get_plan(plan_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
             db: Session = Depends(get_db)):
    plan = plan_service.get_plan(db, plan_id)
    return ok(PlanOut.model_validate(plan), "Plan retrieved.")


@router.patch("/plans/{plan_id}", response_model=ApiResponse[PlanOut])
def update_plan(plan_id: uuid.UUID, data: PlanUpdate, admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    plan = plan_service.update_plan(db, plan_id, data)
    return ok(PlanOut.model_validate(plan), "Plan updated.")


@router.delete("/plans/{plan_id}", response_model=ApiResponse[PlanOut])
def deactivate_plan(plan_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                    db: Session = Depends(get_db)):
    """Soft-delete: sets is_active=False (never DELETEs the row — subscriptions reference it for history)."""
    plan = plan_service.deactivate_plan(db, plan_id)
    return ok(PlanOut.model_validate(plan), "Plan deactivated.")


@router.delete("/plans/{plan_id}/hard")
def delete_plan_hard(plan_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                     db: Session = Depends(get_db)):
    """Hard-delete. Refuses (409) if any subscription references the plan."""
    plan_service.delete_plan(db, plan_id, admin)
    return ok(None, "Plan permanently deleted.")


# ==================== SUBSCRIPTIONS ====================
@router.get("/subscriptions")
def list_subscriptions(
    status: Optional[str] = None,
    page_id: Optional[uuid.UUID] = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    items = subscription_service.list_subscriptions(
        db, status_filter=status, page_id=page_id, offset=offset, limit=limit,
    )
    subs = [SubscriptionOut.model_validate(s).model_dump() for s in items]
    return paginated(subs, len(subs), offset, limit, "Subscriptions retrieved.")


@router.get("/subscriptions/{sub_id}", response_model=ApiResponse[SubscriptionOut])
def get_subscription(sub_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                     db: Session = Depends(get_db)):
    sub = subscription_service.get_subscription(db, sub_id)
    return ok(SubscriptionOut.model_validate(sub), "Subscription retrieved.")


@router.delete("/subscriptions/{sub_id}", response_model=ApiResponse[SubscriptionOut])
def cancel_subscription(sub_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    """Cancel a queued subscription. Returns 400 if not in queued status."""
    sub = subscription_service.cancel_subscription(db, sub_id, admin)
    system_log("subscription_cancelled", subscription_id=str(sub_id), by_admin=admin.email)  # SYSTEM_LOG
    return ok(SubscriptionOut.model_validate(sub), "Subscription cancelled.")


@router.patch("/subscriptions/{sub_id}/days", response_model=ApiResponse[SubscriptionOut])
def adjust_subscription_days(sub_id: uuid.UUID, data: SubscriptionDaysAdjust,
                              admin: models.Admin = Depends(_ADMIN),
                              db: Session = Depends(get_db)):
    """Add or deduct days from an active or queued subscription.
    Send adjustment_days > 0 to add days, < 0 to deduct. Result must be >= 1."""
    sub = subscription_service.adjust_days(db, sub_id, data, admin)
    system_log("subscription_days_adjusted", subscription_id=str(sub_id),  # SYSTEM_LOG
               adjustment=data.adjustment_days, remaining=sub.remaining_days, by_admin=admin.email)
    return ok(SubscriptionOut.model_validate(sub), f"Remaining days updated to {sub.remaining_days}.")


@router.patch("/subscriptions/{sub_id}/payment", response_model=ApiResponse[SubscriptionOut])
def update_subscription_payment(sub_id: uuid.UUID, data: SubscriptionPaymentUpdate,
                                 admin: models.Admin = Depends(_ADMIN),
                                 db: Session = Depends(get_db)):
    """Correct payment method, reference, or note after creation.
    Only fields included in the request body are updated."""
    sub = subscription_service.update_payment(db, sub_id, data, admin)
    system_log("subscription_payment_updated", subscription_id=str(sub_id),  # SYSTEM_LOG
               fields=list(data.model_dump(exclude_unset=True).keys()), by_admin=admin.email)
    return ok(SubscriptionOut.model_validate(sub), "Payment details updated.")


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
    """Admin uploads a product CSV for the given page. Same CSV validation and
    background-processing pipeline as before — only the scoping differs
    (products are scoped to a page's owning customer)."""
    from app.ingest import process_upload
    from app.repositories import page_repo
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    customer_id = page.customer_id

    raw = await file.read()
    try:
        df = pd.read_csv(io.BytesIO(raw))
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Could not parse CSV file: {e}")

    df = df.dropna(how="all").reset_index(drop=True)
    column_map = {c.strip().lower(): c for c in df.columns}
    missing = [col for col in ingest.REQUIRED_FIELDS if col not in column_map]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"CSV is missing required column(s): {', '.join(missing)}. "
                   f"Required columns: {', '.join(ingest.REQUIRED_FIELDS)}.",
        )

    validation = ingest.validate_rows(df)
    if not validation["valid"]:
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content=validation)

    total = len(df)
    job = models.UploadJob(customer_id=customer_id, status="pending", total=total, processed=0)
    db.add(job)
    db.commit()
    db.refresh(job)

    required_column_map = {col: column_map[col] for col in ingest.REQUIRED_FIELDS}
    if "discount_price" in column_map:
        required_column_map["discount_price"] = column_map["discount_price"]
    background_tasks.add_task(process_upload, job.id, customer_id,
                              df.to_dict(orient="records"), required_column_map)

    return ok(
        {"job_id": job.id, "total_rows": total, "page_id": page.id, "customer_id": customer_id},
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

