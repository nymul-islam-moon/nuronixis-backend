"""Admin Routes - /admin/*

Thin controllers — parse the request, delegate to services_admin.*, return the
service result. No db.query() should appear in this file (product moderation
endpoints below are the one legacy exception, kept per the build brief).

Single-operator system: one admin (seeded from `.env`), no roles.
Auth is via the AdminBearer JWT scheme in `app.auth`.
"""
import os
import uuid
import logging
from typing import Optional
from uuid import UUID
from datetime import datetime
from app.system_log import system_log  # SYSTEM_LOG

import io
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, status, Query, UploadFile, File, BackgroundTasks
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app import ingest

from app import auth, models, schemas, truncation, cache
from app.database import get_db
from app.meta_utils import fetch_meta_page
from app.intent import seed_static_phrases
from app.schemas_admin import (
    PlanCreate, PlanUpdate, PlanOut,
    SubscriptionCreate, SubscriptionActivate, SubscriptionCancel, SubscriptionOut,
    PaymentCreate, PaymentOut,
    LLMActivationSetup,
    AdminActionOut, AuditListResponse,
)
from app.services_admin import (
    auth_service,
    customer_service,
    page_service,
    plan_service,
    subscription_service,
    payment_service,
    audit_service,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])


# Re-export for main.py's existing startup call (`admin.sync_admin_from_env`).
sync_admin_from_env = auth_service.sync_admin_from_env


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
    return {"access_token": token, "token_type": "bearer"}


@router.get("/me")
def admin_me(admin: models.Admin = Depends(auth.get_current_admin)):
    return {
        "id": str(admin.id),
        "email": admin.email,
        "full_name": admin.full_name,
    }


# ==================== CUSTOMERS ====================
_ADMIN = auth.get_current_admin


@router.get("/customers")
def list_customers(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    customers = customer_service.list_customers(db)
    return {
        "count": len(customers),
        "customers": [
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
                        "meta_page_id": p.meta_page_id,
                        "is_meta_connected": p.is_meta_connected,
                        "llm_enabled": p.llm_enabled,
                        "llm_expires_at": p.llm_expires_at,
                        "is_active": p.is_active,
                    }
                    for p in c.pages
                ],
            }
            for c in customers
        ],
    }


@router.get("/customers/{customer_id}")
def get_customer(customer_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                 db: Session = Depends(get_db)):
    c = customer_service.get_customer(db, customer_id)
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
                "llm_expires_at": p.llm_expires_at,
                "is_active": p.is_active,
                "created_at": p.created_at,
            }
            for p in c.pages
        ],
    }


@router.post("/customers")
def register_customer(data: schemas.CustomerCreate, admin: models.Admin = Depends(_ADMIN),
                     db: Session = Depends(get_db)):
    c = customer_service.create_customer(db, data)
    system_log("customer_created", customer_id=str(c.id), email=c.email, by_admin=admin.email)  # SYSTEM_LOG
    return {
        "status": "success",
        "message": "Customer created successfully. Now register pages with Meta credentials.",
        "customer_id": c.id,
        "is_active": c.is_active,
    }


@router.post("/customers/{customer_id}/activate")
def activate_customer(customer_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                      db: Session = Depends(get_db)):
    c = customer_service.set_active(db, customer_id, True, admin)
    return {"status": "success", "customer_id": c.id, "is_active": c.is_active}


@router.post("/customers/{customer_id}/deactivate")
def deactivate_customer(customer_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    c = customer_service.set_active(db, customer_id, False, admin)
    return {"status": "success", "customer_id": c.id, "is_active": c.is_active}


@router.post("/customers/{customer_id}/reset-password")
def reset_customer_password(customer_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                            db: Session = Depends(get_db)):
    """Auto-generates a new password, stores its hash, returns the plaintext
    once. The customer must use this password on their next login."""
    c, new_password = customer_service.reset_password(db, customer_id, admin)
    return {
        "status": "success",
        "customer_id": c.id,
        "email": c.email,
        "new_password": new_password,
    }


@router.delete("/customers/{customer_id}")
def delete_customer(customer_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                    db: Session = Depends(get_db)):
    customer_service.delete_customer(db, customer_id, admin)
    return {"status": "success", "message": "Customer deleted"}


# ==================== PAGES ====================
@router.post("/customers/{customer_id}/pages")
def register_page(customer_id: uuid.UUID, data: schemas.PageCreate,
                  admin: models.Admin = Depends(_ADMIN),
                  db: Session = Depends(get_db)):
    """Registration is the Meta verification gate — refuses if Graph API rejects."""
    try:
        result = page_service.register_page(db, customer_id, data, admin)
    except Exception as exc:
        system_log("page_register", result="fail", customer_id=str(customer_id), error=str(exc))  # SYSTEM_LOG
        raise
    system_log("page_register", result="success", customer_id=str(customer_id),  # SYSTEM_LOG
               page_username=data.page_username, meta_page_id=data.meta_page_id, by_admin=admin.email)
    return result


@router.get("/pages")
def list_pages(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    from app.repositories import page_repo
    pages = page_repo.list_all(db)
    return {
        "count": len(pages),
        "pages": [
            {
                "id": p.id,
                "customer_id": str(p.customer_id),
                "page_name": p.page_name,
                "page_username": p.page_username,
                "meta_page_id": p.meta_page_id,
                "is_meta_connected": p.is_meta_connected,
                "llm_enabled": p.llm_enabled,
                "llm_expires_at": p.llm_expires_at,
                "is_active": p.is_active,
                "created_at": p.created_at,
            }
            for p in pages
        ],
    }


@router.post("/pages/{page_id}/activate")
def activate_page(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                  db: Session = Depends(get_db)):
    p = page_service.set_page_active(db, page_id, True, admin)
    return {"status": "success", "page_id": p.id, "is_active": p.is_active,
            "llm_enabled": p.llm_enabled}


@router.post("/pages/{page_id}/deactivate")
def deactivate_page(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                    db: Session = Depends(get_db)):
    p = page_service.set_page_active(db, page_id, False, admin)
    return {"status": "success", "page_id": p.id, "is_active": p.is_active,
            "llm_enabled": p.llm_enabled}


@router.post("/pages/{page_id}/subscription/setup")
def setup_page_subscription(page_id: uuid.UUID, data: LLMActivationSetup,
                            admin: models.Admin = Depends(_ADMIN),
                            db: Session = Depends(get_db)):
    """Record payment and create a ready subscription for the page.
    Clock does NOT start here — call llm/activate to start the timer."""
    sub, payment = subscription_service.setup_for_page(db, page_id, data, admin)
    system_log("subscription_setup", page_id=str(page_id), subscription_id=str(sub.id),  # SYSTEM_LOG
               plan=sub.plan_name, paid_cents=payment.amount_cents,
               method=payment.method, by_admin=admin.email)
    return {
        "status": "ready",
        "message": "Subscription set up. Call POST /admin/pages/{id}/llm/activate to start the timer.",
        "subscription_id": sub.id,
        "plan": sub.plan_name,
        "plan_duration_days": sub.plan_duration_days,
        "paid_cents": payment.amount_cents,
        "payment_method": payment.method,
        "receipt_ref": payment.receipt_ref,
    }


@router.post("/pages/{page_id}/llm/activate")
def activate_page_llm(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                      db: Session = Depends(get_db)):
    """Start or resume LLM for the page.
    First activation: starts the clock (expires_at = now + plan days).
    Re-activation within the paid window: turns bot back on, timer unchanged."""
    try:
        p = page_service.set_llm_enabled(db, page_id, True, admin)
    except Exception as exc:
        system_log("llm_activation", result="fail", page_id=str(page_id), error=str(exc))  # SYSTEM_LOG
        raise
    system_log("llm_activation", result="success", page_id=str(page_id),  # SYSTEM_LOG
               llm_expires_at=str(p.llm_expires_at), by_admin=admin.email)
    return {
        "status": "success",
        "page_id": p.id,
        "llm_enabled": p.llm_enabled,
        "llm_activated_at": p.llm_activated_at,
        "llm_expires_at": p.llm_expires_at,
    }


@router.post("/pages/{page_id}/llm/deactivate")
def deactivate_page_llm(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    """Turn LLM off. Timer keeps running — re-activate before expires_at to resume."""
    p = page_service.set_llm_enabled(db, page_id, False, admin)
    system_log("llm_deactivation", page_id=str(page_id), llm_expires_at=str(p.llm_expires_at),  # SYSTEM_LOG
               by_admin=admin.email)
    return {
        "status": "success",
        "page_id": p.id,
        "llm_enabled": p.llm_enabled,
        "llm_expires_at": p.llm_expires_at,
        "message": "LLM deactivated. Timer is still running toward expires_at.",
    }


@router.delete("/pages/{page_id}")
def delete_page(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    return page_service.delete_page(db, page_id, admin)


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
    try:
        page_info = fetch_meta_page(p.meta_page_access_token, p.meta_page_id)
        return {
            "status": "ok",
            "page_id": p.id,
            "meta_page_id": p.meta_page_id,
            "stored_page_name": p.page_name,
            "page_info": page_info,
        }
    except HTTPException as e:
        return {
            "status": "failed",
            "page_id": p.id,
            "meta_page_id": p.meta_page_id,
            "stored_page_name": p.page_name,
            "error": e.detail,
        }


@router.get("/pages/{page_id}")
def get_page(page_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    from app.repositories import page_repo
    p = page_repo.get_by_id(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    return {
        "id": p.id,
        "customer_id": str(p.customer_id),
        "page_name": p.page_name,
        "page_username": p.page_username,
        "meta_page_id": p.meta_page_id,
        "is_meta_connected": p.is_meta_connected,
        "llm_enabled": p.llm_enabled,
        "llm_activated_at": p.llm_activated_at,
        "llm_expires_at": p.llm_expires_at,
        "is_active": p.is_active,
        "created_at": p.created_at,
    }


# ==================== PLANS ====================
@router.get("/plans", response_model=list[PlanOut])
def list_plans(only_active: bool = False, admin: models.Admin = Depends(_ADMIN),
               db: Session = Depends(get_db)):
    return plan_service.list_plans(db, only_active=only_active)


@router.post("/plans", response_model=PlanOut)
def create_plan(data: PlanCreate, admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    plan = plan_service.create_plan(db, data)
    system_log("plan_created", plan_id=str(plan.id), display_name=plan.display_name,  # SYSTEM_LOG
               duration_days=plan.duration_days, price_cents=plan.price_cents, by_admin=admin.email)
    return plan


@router.patch("/plans/{plan_id}", response_model=PlanOut)
def update_plan(plan_id: uuid.UUID, data: PlanUpdate, admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    return plan_service.update_plan(db, plan_id, data)


@router.delete("/plans/{plan_id}", response_model=PlanOut)
def deactivate_plan(plan_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                    db: Session = Depends(get_db)):
    """Soft-delete: sets is_active=False (never DELETEs the row — plans are
    referenced by subscriptions for history)."""
    return plan_service.deactivate_plan(db, plan_id)


@router.delete("/plans/{plan_id}/hard", status_code=204)
def delete_plan_hard(plan_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                     db: Session = Depends(get_db)):
    """Hard-delete the plan row. Refuses (409) if any subscription references it —
    deactivate first, and hard-delete only when the history is no longer needed."""
    plan_service.delete_plan(db, plan_id, admin)
    return None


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
    return {
        "count": len(items),
        "offset": offset,
        "limit": limit,
        "items": [SubscriptionOut.model_validate(s).model_dump() for s in items],
    }


@router.get("/subscriptions/{sub_id}", response_model=SubscriptionOut)
def get_subscription(sub_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                     db: Session = Depends(get_db)):
    return subscription_service.get_subscription(db, sub_id)


@router.post("/subscriptions", response_model=SubscriptionOut)
def create_subscription(data: SubscriptionCreate, admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    sub = subscription_service.create_pending(
        db, page_id=data.page_id, plan_id=data.plan_id, admin=admin, notes=data.notes,
    )
    system_log("subscription_created", subscription_id=str(sub.id), page_id=str(data.page_id),  # SYSTEM_LOG
               plan_id=str(data.plan_id), by_admin=admin.email)
    return sub


@router.post("/subscriptions/{sub_id}/activate", response_model=SubscriptionOut)
def activate_subscription(sub_id: uuid.UUID, data: SubscriptionActivate,
                          admin: models.Admin = Depends(_ADMIN),
                          db: Session = Depends(get_db)):
    try:
        sub = subscription_service.activate(db, sub_id, admin, notes=data.notes)
    except Exception as exc:
        system_log("llm_activation", result="fail", subscription_id=str(sub_id), error=str(exc))  # SYSTEM_LOG
        raise
    system_log("llm_activation", result="success", subscription_id=str(sub.id),  # SYSTEM_LOG
               page_id=str(sub.page_id), expires_at=str(sub.expires_at), by_admin=admin.email)
    return sub


@router.post("/subscriptions/{sub_id}/cancel", response_model=SubscriptionOut)
def cancel_subscription(sub_id: uuid.UUID, data: SubscriptionCancel,
                        admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    return subscription_service.cancel(db, sub_id, admin, reason=data.reason)


@router.post("/subscriptions/{sub_id}/suspend", response_model=SubscriptionOut)
def suspend_subscription(sub_id: uuid.UUID, data: SubscriptionCancel,
                         admin: models.Admin = Depends(_ADMIN),
                         db: Session = Depends(get_db)):
    return subscription_service.suspend(db, sub_id, admin, reason=data.reason)


# ==================== PAYMENTS ====================
@router.post("/subscriptions/{sub_id}/payments", response_model=PaymentOut)
def record_payment(sub_id: uuid.UUID, data: PaymentCreate,
                   admin: models.Admin = Depends(_ADMIN),
                   db: Session = Depends(get_db)):
    pay = subscription_service.record_payment(db, sub_id, data, admin)
    system_log("payment_recorded", payment_id=str(pay.id), subscription_id=str(sub_id),  # SYSTEM_LOG
               amount_cents=pay.amount_cents, method=pay.method, by_admin=admin.email)
    return pay


@router.get("/subscriptions/{sub_id}/payments", response_model=list[PaymentOut])
def list_payments(sub_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                  db: Session = Depends(get_db)):
    return payment_service.list_for_subscription(db, sub_id)


# ==================== AUDIT ====================
@router.get("/audit-log", response_model=AuditListResponse)
def list_audit(
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    admin_id: Optional[uuid.UUID] = None,
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=500),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    total, items = audit_service.list_actions(
        db, target_type=target_type, target_id=target_id, admin_id=admin_id,
        page=page, size=size,
    )
    return {
        "total": total,
        "page": page,
        "size": size,
        "items": [AdminActionOut.model_validate(a).model_dump() for a in items],
    }


# ==================== OPS ====================
@router.get("/verify-meta")
def verify_meta(admin: models.Admin = Depends(auth.get_current_admin)):
    page_info = fetch_meta_page(os.getenv("META_PAGE_ACCESS_TOKEN"), os.getenv("META_PAGE_ID"))
    return {"status": "success", "page_info": page_info}


@router.post("/reset-all")
async def reset_all(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    """DANGER: Truncate all customer/product/order data. Keeps admin + reseeds phrases."""
    wiped = {}
    for model, name in [
        (models.CartItem, "cart_items"),
        (models.Cart, "carts"),
        (models.Order, "orders"),
        (models.ConversationSession, "conversation_sessions"),
        (models.IntentCache, "intent_cache"),
        (models.UploadJob, "upload_jobs"),
        (models.Product, "products"),
        (models.CustomerProfile, "customer_profiles"),
        (models.Page, "pages"),
        (models.Customer, "customers"),
    ]:
        count = db.query(model).delete()
        db.commit()
        wiped[name] = count

    seed_static_phrases(db)
    auth_service.sync_admin_from_env(db)

    seed_count = db.query(models.SeedPhrase).count()
    admin_count = db.query(models.Admin).count()

    return {
        "status": "reset complete",
        "wiped": wiped,
        "reseeded": {"seed_phrases": seed_count, "admins": admin_count},
    }


# ==================== PRODUCT UPLOAD (admin uploads on behalf of a customer) ====================
@router.get("/products/upload-template")
def admin_product_upload_template(admin: models.Admin = Depends(_ADMIN)):
    """Returns the CSV column contract for admin product uploads: which columns
    are required, which are optional, and how extras are handled. Use this to
    build/validate a CSV before calling POST /admin/pages/{page_id}/products/upload."""
    from app.main import REQUIRED_PRODUCT_COLUMNS
    return {
        "status": "success",
        "description": "Required columns for admin product CSV upload",
        "required_columns": list(REQUIRED_PRODUCT_COLUMNS),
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
    }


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
    from app.main import REQUIRED_PRODUCT_COLUMNS, process_upload
    page = db.query(models.Page).filter(models.Page.id == page_id).first()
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
    missing = [col for col in REQUIRED_PRODUCT_COLUMNS if col not in column_map]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"CSV is missing required column(s): {', '.join(missing)}. "
                   f"Required columns: {', '.join(REQUIRED_PRODUCT_COLUMNS)}.",
        )

    validation = ingest.validate_rows(df)
    if not validation["valid"]:
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content=validation)

    total = len(df)
    job = models.UploadJob(customer_id=customer_id, status="pending", total=total, processed=0)
    db.add(job)
    db.commit()
    db.refresh(job)

    required_column_map = {col: column_map[col] for col in REQUIRED_PRODUCT_COLUMNS}
    if "discount_price" in column_map:
        required_column_map["discount_price"] = column_map["discount_price"]
    background_tasks.add_task(process_upload, job.id, customer_id,
                              df.to_dict(orient="records"), required_column_map)

    return {"job_id": job.id, "total_rows": total, "page_id": page.id, "customer_id": customer_id}


@router.get("/upload-status/{job_id}")
def admin_upload_status(job_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    """Look up any upload job by ID (admin sees across all customers)."""
    job = db.query(models.UploadJob).filter(models.UploadJob.id == job_id).first()
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload job not found")
    return {
        "id": job.id,
        "customer_id": job.customer_id,
        "status": job.status,
        "total": job.total,
        "processed": job.processed,
        "inserted": job.processed,  # rows committed to DB (== processed; batches commit as they succeed)
        "error": job.error,
    }


# ==================== TRUNCATE ====================
@router.post("/truncate")
def admin_truncate(
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    """Wipe conversational and commerce data across ALL customers: products,
    end-customer chats, carts, orders, upload jobs, intent cache, conversation
    sessions. Preserves: admins, customers, pages + credentials, business
    profile setup (address/hours/policy), plans, LLM subscriptions, payments,
    audit log. Catalog summaries cleared so they regenerate on next upload."""
    counts = truncation.wipe_all_data(db)
    # Clear per-customer cache buckets across the board.
    customer_ids = [row[0] for row in db.query(models.Customer.id).all()]
    for cid in customer_ids:
        cache.clear_customer_cache(str(cid))
    return {
        "status": "success",
        "scope": "admin",
        "customers_affected": len(customer_ids),
        "deleted": counts,
    }
