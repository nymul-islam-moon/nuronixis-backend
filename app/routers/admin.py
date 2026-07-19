"""Admin Routes - /admin/*

Thin controllers — parse the request, delegate to services_admin.*, return the
service result. No db.query() should appear in this file (product moderation
endpoints below are the one legacy exception, kept per the build brief).

Roles: super_admin | moderator | support. Enforced via `auth_deps.require_role`.
Auth is via the AdminBearer JWT scheme in `app.auth`.
"""
import os
import uuid
import logging
from typing import Optional
from uuid import UUID
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.orm import Session

from app import auth, models, schemas
from app.database import get_db
from app.auth_deps import require_role
from app.meta_utils import fetch_meta_page
from app.intent import seed_static_phrases
from app.schemas_admin import (
    PlanCreate, PlanUpdate, PlanOut,
    SubscriptionCreate, SubscriptionActivate, SubscriptionCancel, SubscriptionOut,
    PaymentCreate, PaymentOut,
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
    admin = auth_service.admin_login(db, credentials.email, credentials.password)
    token = auth.create_access_token({"email": admin.email, "type": "admin"})
    return {"access_token": token, "token_type": "bearer"}


@router.get("/me")
def admin_me(admin: models.Admin = Depends(auth.get_current_admin)):
    return {
        "id": admin.id,
        "email": admin.email,
        "full_name": admin.full_name,
        "role": admin.role,
        "is_active": admin.is_active,
    }


# ==================== CUSTOMERS ====================
_MOD = require_role("super_admin", "moderator")
_SUPER = require_role("super_admin")


@router.get("/customers")
def list_customers(admin: models.Admin = Depends(_MOD), db: Session = Depends(get_db)):
    customers = customer_service.list_customers(db)
    return {
        "count": len(customers),
        "customers": [
            {
                "id": c.id,
                "email": c.email,
                "company_name": c.company_name,
                "primary_contact_name": c.primary_contact_name,
                "account_status": c.account_status,
                "total_active_pages": c.total_active_pages,
                "created_at": c.created_at,
                "pages_count": len(c.pages),
                "pages": [
                    {
                        "id": p.id,
                        "page_name": p.page_name,
                        "meta_page_id": p.meta_page_id,
                        "llm_enabled": p.llm_enabled,
                        "llm_expires_at": p.llm_expires_at,
                    }
                    for p in c.pages
                ],
            }
            for c in customers
        ],
    }


@router.get("/customers/{customer_id}")
def get_customer(customer_id: uuid.UUID, admin: models.Admin = Depends(_MOD),
                 db: Session = Depends(get_db)):
    c = customer_service.get_customer(db, customer_id)
    return {
        "id": c.id,
        "email": c.email,
        "company_name": c.company_name,
        "primary_contact_name": c.primary_contact_name,
        "primary_contact_phone": c.primary_contact_phone,
        "company_address": c.company_address,
        "account_status": c.account_status,
        "total_pages_quota": c.total_pages_quota,
        "total_active_pages": c.total_active_pages,
        "created_at": c.created_at,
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
def register_customer(data: schemas.CustomerCreate, admin: models.Admin = Depends(_MOD),
                     db: Session = Depends(get_db)):
    c = customer_service.create_customer(db, data)
    return {
        "status": "success",
        "message": "Customer created successfully. Now register pages with Meta credentials.",
        "customer_id": c.id,
    }


@router.delete("/customers/{customer_id}")
def delete_customer(customer_id: uuid.UUID, admin: models.Admin = Depends(_SUPER),
                    db: Session = Depends(get_db)):
    customer_service.delete_customer(db, customer_id, admin)
    return {"status": "success", "message": "Customer deleted"}


# ==================== PAGES ====================
@router.post("/customers/{customer_id}/pages")
def register_page(customer_id: uuid.UUID, data: schemas.PageCreate,
                  admin: models.Admin = Depends(_MOD),
                  db: Session = Depends(get_db)):
    """Registration is the Meta verification gate — refuses if Graph API rejects."""
    return page_service.register_page(db, customer_id, data, admin)


@router.get("/pages")
def list_pages(admin: models.Admin = Depends(_MOD), db: Session = Depends(get_db)):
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


@router.get("/pages/{page_id}")
def get_page(page_id: int, admin: models.Admin = Depends(_MOD), db: Session = Depends(get_db)):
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
def list_plans(only_active: bool = False, admin: models.Admin = Depends(_SUPER),
               db: Session = Depends(get_db)):
    return plan_service.list_plans(db, only_active=only_active)


@router.post("/plans", response_model=PlanOut)
def create_plan(data: PlanCreate, admin: models.Admin = Depends(_SUPER),
                db: Session = Depends(get_db)):
    return plan_service.create_plan(db, data)


@router.patch("/plans/{plan_id}", response_model=PlanOut)
def update_plan(plan_id: int, data: PlanUpdate, admin: models.Admin = Depends(_SUPER),
                db: Session = Depends(get_db)):
    return plan_service.update_plan(db, plan_id, data)


@router.delete("/plans/{plan_id}", response_model=PlanOut)
def deactivate_plan(plan_id: int, admin: models.Admin = Depends(_SUPER),
                    db: Session = Depends(get_db)):
    """Soft-delete: sets is_active=False (never DELETEs the row — plans are
    referenced by subscriptions for history)."""
    return plan_service.deactivate_plan(db, plan_id)


# ==================== SUBSCRIPTIONS ====================
@router.get("/subscriptions")
def list_subscriptions(
    status: Optional[str] = None,
    page_id: Optional[int] = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    admin: models.Admin = Depends(_MOD),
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
def get_subscription(sub_id: int, admin: models.Admin = Depends(_MOD),
                     db: Session = Depends(get_db)):
    return subscription_service.get_subscription(db, sub_id)


@router.post("/subscriptions", response_model=SubscriptionOut)
def create_subscription(data: SubscriptionCreate, admin: models.Admin = Depends(_MOD),
                        db: Session = Depends(get_db)):
    return subscription_service.create_pending(
        db, page_id=data.page_id, plan_id=data.plan_id, admin=admin, notes=data.notes,
    )


@router.post("/subscriptions/{sub_id}/activate", response_model=SubscriptionOut)
def activate_subscription(sub_id: int, data: SubscriptionActivate,
                          admin: models.Admin = Depends(_MOD),
                          db: Session = Depends(get_db)):
    return subscription_service.activate(db, sub_id, admin, notes=data.notes)


@router.post("/subscriptions/{sub_id}/cancel", response_model=SubscriptionOut)
def cancel_subscription(sub_id: int, data: SubscriptionCancel,
                        admin: models.Admin = Depends(_MOD),
                        db: Session = Depends(get_db)):
    return subscription_service.cancel(db, sub_id, admin, reason=data.reason)


@router.post("/subscriptions/{sub_id}/suspend", response_model=SubscriptionOut)
def suspend_subscription(sub_id: int, data: SubscriptionCancel,
                         admin: models.Admin = Depends(_MOD),
                         db: Session = Depends(get_db)):
    return subscription_service.suspend(db, sub_id, admin, reason=data.reason)


# ==================== PAYMENTS ====================
@router.post("/subscriptions/{sub_id}/payments", response_model=PaymentOut)
def record_payment(sub_id: int, data: PaymentCreate,
                   admin: models.Admin = Depends(_MOD),
                   db: Session = Depends(get_db)):
    return subscription_service.record_payment(db, sub_id, data, admin)


@router.get("/subscriptions/{sub_id}/payments", response_model=list[PaymentOut])
def list_payments(sub_id: int, admin: models.Admin = Depends(_MOD),
                  db: Session = Depends(get_db)):
    return payment_service.list_for_subscription(db, sub_id)


# ==================== AUDIT ====================
@router.get("/audit-log", response_model=AuditListResponse)
def list_audit(
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    admin_id: Optional[int] = None,
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=500),
    admin: models.Admin = Depends(_MOD),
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
async def reset_all(admin: models.Admin = Depends(_SUPER), db: Session = Depends(get_db)):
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
        (models.ProductSchema, "product_schemas"),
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

    print(f"[DEV RESET] wiped={wiped} reseeded={{'seed_phrases': {seed_count}, 'admins': {admin_count}}}", flush=True)
    return {
        "status": "reset complete",
        "wiped": wiped,
        "reseeded": {"seed_phrases": seed_count, "admins": admin_count},
    }


# ==================== PRODUCT MODERATION (legacy — kept) ====================
@router.get("/products/pending")
def admin_list_pending_products(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    customer_id: Optional[UUID] = None,
    admin: models.Admin = Depends(auth.get_current_admin),
    db: Session = Depends(get_db),
):
    """List all products awaiting admin review (paginated)."""
    query = db.query(models.Product).filter(models.Product.status == "pending_review")
    if customer_id:
        query = query.filter(models.Product.customer_id == customer_id)
    total_count = query.count()
    products = query.order_by(models.Product.created_at.desc()).offset(skip).limit(limit).all()
    return {
        "total_count": total_count,
        "skip": skip,
        "limit": limit,
        "products": [
            {
                "id": str(p.id),
                "customer_id": str(p.customer_id),
                "product_name": p.product_name,
                "category": p.category,
                "price": float(p.price) if p.price else 0,
                "stock": p.stock,
                "status": p.status,
                "created_at": p.created_at.isoformat() if p.created_at else None,
            }
            for p in products
        ],
    }


@router.post("/products/{product_id}/approve")
def admin_approve_product(product_id: UUID, admin: models.Admin = Depends(auth.get_current_admin),
                          db: Session = Depends(get_db)):
    product = db.query(models.Product).filter(models.Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    if product.status == "approved":
        return {"status": "already_approved", "product_id": str(product_id)}
    product.status = "approved"
    db.add(product)
    db.commit()
    db.refresh(product)
    logger.info(f"[ADMIN] Admin approved product {product_id}")
    return {"status": "success", "product_id": str(product_id), "product_status": product.status}


@router.post("/products/{product_id}/reject")
def admin_reject_product(product_id: UUID, reason: Optional[str] = None,
                         admin: models.Admin = Depends(auth.get_current_admin),
                         db: Session = Depends(get_db)):
    product = db.query(models.Product).filter(models.Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    if product.status == "rejected":
        return {"status": "already_rejected", "product_id": str(product_id)}
    product.status = "rejected"
    db.add(product)
    db.commit()
    db.refresh(product)
    logger.info(f"[ADMIN] Admin rejected product {product_id}")
    return {
        "status": "success",
        "product_id": str(product_id),
        "product_status": product.status,
        "rejection_reason": reason,
    }
