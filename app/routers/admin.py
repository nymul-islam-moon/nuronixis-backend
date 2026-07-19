"""Admin Routes - /admin/* endpoints

All admin-related endpoints for managing customers, verifying Meta connection,
and admin authentication.

Endpoints:
  POST /admin/login — Admin login (returns JWT)
  GET /admin/customers — List all customers
  GET /admin/customers/{customer_id} — Get customer details
  POST /admin/customers — Register new customer (requires Meta verification)
  DELETE /admin/customers/{customer_id} — Delete customer
  GET /admin/verify-meta — Verify platform's Meta connection
  POST /admin/dev-reset — Dev-only: wipe and reseed data (ENVIRONMENT=development only)
"""

from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.orm import Session
import os
import uuid
import logging
from typing import Optional
from uuid import UUID
from datetime import datetime

from app import models, schemas, auth
from app.database import get_db
from app.meta_utils import fetch_meta_page, subscribe_page_to_webhook
from app.intent import seed_static_phrases

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])


def sync_admin_from_env(db: Session):
    """Idempotent: sync admin from .env — updates if exists, creates if not."""
    email = os.getenv("ADMIN_EMAIL", "admin@example.com")
    password = os.getenv("ADMIN_PASSWORD", "defaultpassword")
    admin = db.query(models.Admin).filter(models.Admin.email == email).first()
    if admin:
        admin.password = auth.hash_password(password)
    else:
        admin = models.Admin(email=email, password=auth.hash_password(password))
        db.add(admin)
    db.commit()
    print(f"[ADMIN SYNC] Admin updated from .env — email={email}", flush=True)


@router.post("/login")
def admin_login(credentials: schemas.AdminLogin, db: Session = Depends(get_db)):
    admin = db.query(models.Admin).filter(models.Admin.email == credentials.email).first()
    if not admin or not auth.verify_password(credentials.password, admin.password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password.")
    access_token = auth.create_access_token({"email": admin.email, "type": "admin"})
    return {"access_token": access_token, "token_type": "bearer"}


@router.get("/customers")
def list_customers(admin: models.Admin = Depends(auth.get_current_admin), db: Session = Depends(get_db)):
    customers = db.query(models.Customer).order_by(models.Customer.created_at.desc()).all()
    result = []
    for c in customers:
        result.append({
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
        })
    return {"count": len(result), "customers": result}


@router.get("/customers/{customer_id}")
def get_customer(customer_id: uuid.UUID, admin: models.Admin = Depends(auth.get_current_admin), db: Session = Depends(get_db)):
    customer = db.query(models.Customer).filter(models.Customer.id == customer_id).first()
    if not customer:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    return {
        "id": customer.id,
        "email": customer.email,
        "company_name": customer.company_name,
        "primary_contact_name": customer.primary_contact_name,
        "primary_contact_phone": customer.primary_contact_phone,
        "company_address": customer.company_address,
        "account_status": customer.account_status,
        "total_pages_quota": customer.total_pages_quota,
        "total_active_pages": customer.total_active_pages,
        "created_at": customer.created_at,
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
                "business_profile": {
                    "business_name": p.business_profile.business_name if p.business_profile else None,
                    "business_type": p.business_profile.business_type if p.business_profile else None,
                } if p.business_profile else None,
            }
            for p in customer.pages
        ],
    }


@router.post("/customers")
def register_customer(data: schemas.CustomerCreate, admin: models.Admin = Depends(auth.get_current_admin), db: Session = Depends(get_db)):
    if db.query(models.Customer).filter(models.Customer.email == data.email).first():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A customer with this email already exists.")

    customer = models.Customer(
        email=data.email,
        password=auth.hash_password(data.password),
        company_name=data.company_name,
        primary_contact_name=data.primary_contact_name,
        primary_contact_phone=data.primary_contact_phone,
        primary_contact_email=data.primary_contact_email,
        company_address=data.company_address,
        company_city=data.company_city,
        company_country=data.company_country,
        company_phone=data.company_phone,
        billing_email=data.billing_email or data.email,
        account_status="active",
        account_verified=True,
    )
    db.add(customer)
    db.commit()
    db.refresh(customer)

    return {
        "status": "success",
        "message": "Customer created successfully. Now register pages with Meta credentials.",
        "customer_id": customer.id,
    }


@router.post("/customers/{customer_id}/pages")
def register_page(
    customer_id: uuid.UUID,
    data: schemas.PageCreate,
    admin: models.Admin = Depends(auth.get_current_admin),
    db: Session = Depends(get_db)
):
    customer = db.query(models.Customer).filter(models.Customer.id == customer_id).first()
    if not customer:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")

    if db.query(models.Page).filter(models.Page.page_username == data.page_username).first():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Page username already exists")

    page_info = fetch_meta_page(data.meta_page_access_token, data.meta_page_id)
    page_name = page_info.get("name")
    meta_page_id = data.meta_page_id or page_info.get("id")

    page = models.Page(
        customer_id=customer.id,
        page_name=page_name,
        page_username=data.page_username,
        page_password_hash=auth.hash_password(data.page_password),
        meta_app_id=data.meta_app_id,
        meta_app_secret=data.meta_app_secret,
        meta_page_id=meta_page_id,
        meta_page_access_token=data.meta_page_access_token,
        meta_webhook_verify_token=data.meta_webhook_verify_token,
        is_meta_connected=True,
        meta_connection_verified_at=datetime.utcnow(),
    )
    db.add(page)
    db.commit()
    db.refresh(page)

    business_profile = models.BusinessProfile(
        page_id=page.id,
        business_name=page_name,
    )
    db.add(business_profile)
    db.commit()
    db.refresh(business_profile)

    webhook_subscribed, webhook_note = subscribe_page_to_webhook(meta_page_id, data.meta_page_access_token)

    admin_action = models.AdminAction(
        admin_id=admin.id,
        action_type="register_page",
        target_type="page",
        target_id=str(page.id),
        action_details={
            "page_name": page_name,
            "customer_id": str(customer_id),
            "meta_page_id": meta_page_id
        }
    )
    db.add(admin_action)
    db.commit()

    return {
        "status": "success",
        "message": f"Page '{page_name}' registered successfully.",
        "page_id": page.id,
        "page_name": page_name,
        "meta_page_id": meta_page_id,
        "is_meta_connected": True,
        "webhook_subscribed": webhook_subscribed,
        "webhook_note": webhook_note,
    }


@router.delete("/customers/{customer_id}")
def delete_customer(customer_id: uuid.UUID, admin: models.Admin = Depends(auth.get_current_admin), db: Session = Depends(get_db)):
    customer = db.query(models.Customer).filter(models.Customer.id == customer_id).first()
    if not customer:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    db.query(models.Page).filter(models.Page.customer_id == customer_id).delete()
    db.delete(customer)
    db.commit()
    return {"status": "success", "message": "Customer deleted"}


@router.get("/verify-meta")
def verify_meta(admin: models.Admin = Depends(auth.get_current_admin)):
    page_info = fetch_meta_page(os.getenv("META_PAGE_ACCESS_TOKEN"), os.getenv("META_PAGE_ID"))
    return {"status": "success", "page_info": page_info}


@router.post("/reset-all")
async def reset_all(admin: models.Admin = Depends(auth.get_current_admin), db: Session = Depends(get_db)):
    """⚠️ DANGER: Truncate all data except admin.

    Wipes all customer/product/order/conversation data in one call.
    Keeps admin login credentials (synced from .env) and re-seeds static phrases.
    Requires admin JWT authentication. Use with extreme caution!"""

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
    sync_admin_from_env(db)

    seed_count = db.query(models.SeedPhrase).count()
    admin_count = db.query(models.Admin).count()

    print(f"[DEV RESET] wiped={wiped} reseeded={{'seed_phrases': {seed_count}, 'admins': {admin_count}}}", flush=True)

    return {
        "status": "reset complete",
        "wiped": wiped,
        "reseeded": {"seed_phrases": seed_count, "admins": admin_count},
    }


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
        ]
    }


@router.post("/products/{product_id}/approve")
def admin_approve_product(
    product_id: UUID,
    admin: models.Admin = Depends(auth.get_current_admin),
    db: Session = Depends(get_db),
):
    """Approve a product for customer-facing search & catalog."""
    product = db.query(models.Product).filter(models.Product.id == product_id).first()

    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    if product.status == "approved":
        return {
            "status": "already_approved",
            "message": "Product was already approved",
            "product_id": str(product_id)
        }

    product.status = "approved"
    db.add(product)
    db.commit()
    db.refresh(product)

    logger.info(f"[ADMIN] Admin approved product {product_id}")

    return {
        "status": "success",
        "message": f"Product '{product.product_name}' approved",
        "product_id": str(product_id),
        "product_status": product.status
    }


@router.post("/products/{product_id}/reject")
def admin_reject_product(
    product_id: UUID,
    reason: Optional[str] = None,
    admin: models.Admin = Depends(auth.get_current_admin),
    db: Session = Depends(get_db),
):
    """Reject a product (won't appear in customer search/catalog)."""
    product = db.query(models.Product).filter(models.Product.id == product_id).first()

    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    if product.status == "rejected":
        return {
            "status": "already_rejected",
            "message": "Product was already rejected",
            "product_id": str(product_id)
        }

    product.status = "rejected"
    db.add(product)
    db.commit()
    db.refresh(product)

    logger.info(f"[ADMIN] Admin rejected product {product_id}")

    return {
        "status": "success",
        "message": f"Product '{product.product_name}' rejected",
        "product_id": str(product_id),
        "product_status": product.status,
        "rejection_reason": reason
    }
