from fastapi import FastAPI, Depends, HTTPException, status, Request, Query, BackgroundTasks, UploadFile, File
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from slowapi.errors import RateLimitExceeded
from typing import Optional
import os
import io
import uuid
import hmac
import hashlib
import json
import asyncio
import httpx
import pandas as pd
import time
import random
from decimal import Decimal
from datetime import datetime, timedelta
from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.database import engine, get_db, Base, SessionLocal
from app import models, auth, schemas, ingest, intent, hybrid_search, inventory, cache, rate_limiting
from app import data_enrichment_merged
from app.messenger import process_messaging_event, send_text_message
from app.meta_utils import fetch_meta_page, subscribe_page_to_webhook
from app.routers import admin

load_dotenv()

# pgvector's type needs the extension to exist before create_all() creates
# tables with a vector(...) column. pg_trgm backs search.py's Layer-2 fuzzy
# match (trigram similarity on product_name).
with engine.connect() as conn:
    conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    conn.commit()

# Create tables
Base.metadata.create_all(bind=engine)

# Trigram GIN indexes for fuzzy match — need their tables to already exist, so
# these run after create_all(). ix_seedphrase_phrase_trgm backs app.intent's
# Stage -1 seed-table fuzzy match (greeting/identity_probe typo variants).
# Full-text search GIN index on search_text backs Layer 2.5 keyword search.
with engine.connect() as conn:
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_products_name_trgm "
        "ON products USING gin (product_name gin_trgm_ops)"
    ))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_seedphrase_phrase_trgm "
        "ON seed_phrases USING gin (phrase gin_trgm_ops)"
    ))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS idx_products_search_text_gin "
        "ON products USING gin(to_tsvector('english', search_text))"
    ))
    conn.commit()

REQUIRED_PRODUCT_COLUMNS = ["product_name", "category", "price", "stock", "description", "post_link"]
NORMALIZE_BATCH_SIZE = 15

# In-memory inbox of messages received via the webhook. NOT persisted — cleared
# on restart. Newest appended last; capped to the most recent entries.
RECENT_MESSAGES = []
MAX_RECENT = 200


def sync_admin_from_env(db: Session):
    """Always-sync (not seed-once): overwrites the single admin row's
    email+password from .env on EVERY startup, so editing .env + restarting
    always takes effect — including changing ADMIN_EMAIL itself, which is why
    this looks up the admin row by "first row" (single-admin system) rather
    than by matching email."""
    admin_email = os.getenv("ADMIN_EMAIL")
    admin_password = os.getenv("ADMIN_PASSWORD")

    if not admin_email or not admin_password:
        print("[ADMIN SYNC] .env ADMIN_EMAIL/ADMIN_PASSWORD not set — skipping")
        return

    existing = db.query(models.Admin).first()
    if existing:
        existing.email = admin_email
        existing.password = auth.hash_password(admin_password)
        db.commit()
        print(f"[ADMIN SYNC] Admin updated from .env — email={admin_email}")
    else:
        new_admin = models.Admin(email=admin_email, password=auth.hash_password(admin_password))
        db.add(new_admin)
        db.commit()
        print(f"[ADMIN SYNC] Admin created from .env — email={admin_email}")


_admin_sync_db = SessionLocal()
try:
    sync_admin_from_env(_admin_sync_db)
finally:
    _admin_sync_db.close()

app = FastAPI(title="CueBeeTest API")

# Add rate limiter
app.state.limiter = rate_limiting.limiter
app.add_exception_handler(RateLimitExceeded, rate_limiting.custom_rate_limit_exceeded_handler)

# Include routers
app.include_router(admin.router)  # /admin/* — admin endpoints

# TODO: Include customer and public routers when migrated from main.py
# app.include_router(customer_routes.router)
# app.include_router(public_routes.router)

CACHE_CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60
CART_CLEANUP_INTERVAL_SECONDS = 60 * 60  # 1 hour — more frequent for 12h expiry


async def _intent_cache_cleanup_loop():
    """Runs cleanup_intent_cache() once/day and cleanup_expired_carts() every hour for
    the life of the app. No extra scheduler dependency — just asyncio background tasks."""
    while True:
        db = SessionLocal()
        try:
            intent.cleanup_intent_cache(db)
        finally:
            db.close()
        await asyncio.sleep(CACHE_CLEANUP_INTERVAL_SECONDS)


async def _cart_cleanup_loop():
    """Runs cleanup_expired_carts() hourly to remove 12-hour-expired carts."""
    while True:
        db = SessionLocal()
        try:
            intent.cleanup_expired_carts(db)
        finally:
            db.close()
        await asyncio.sleep(CART_CLEANUP_INTERVAL_SECONDS)


@app.on_event("startup")
async def _start_intent_cache_cleanup_scheduler():
    asyncio.create_task(_intent_cache_cleanup_loop())
    asyncio.create_task(_cart_cleanup_loop())


@app.on_event("startup")
def _expire_due_subscriptions_once():
    """Sweep any subscriptions whose expires_at has already passed to 'expired'
    and mirror onto Page.llm_enabled=False. Runs once at startup."""
    from app.services_admin import subscription_service as _subs
    _db = SessionLocal()
    try:
        _subs.expire_due(_db)
    finally:
        _db.close()


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc):
    problems = []
    for err in exc.errors():
        loc = [str(x) for x in err.get("loc", []) if x != "body"]
        field = ".".join(loc) if loc else "request"
        msg = err.get("msg", "")
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, "):]
        problems.append(f"{field}: {msg}")
    return JSONResponse(status_code=422, content={"detail": "; ".join(problems)})




def bootstrap_customer_from_env(db: Session):
    """One-time startup seed: if the Customer table is completely empty, create
    exactly ONE customer+page from .env's Meta credentials, verified against the
    real Graph API via the same fetch_meta_page() used by POST /authorize/customers.
    Never runs again once any customer exists; never crashes startup on missing or
    invalid .env creds — this is a soft skip either way, not a hard requirement."""
    if db.query(models.Customer).first() is not None:
        print("[BOOTSTRAP] Customer(s) already exist — skipping .env bootstrap")
        return

    app_id = os.getenv("META_APP_ID")
    app_secret = os.getenv("META_APP_SECRET")
    page_access_token = os.getenv("META_PAGE_ACCESS_TOKEN")
    webhook_verify_token = os.getenv("META_WEBHOOK_VERIFY_TOKEN")
    page_id = os.getenv("META_PAGE_ID")  # optional, same as register_customer

    if not all([app_id, app_secret, page_access_token, webhook_verify_token]):
        print("[BOOTSTRAP] No customers in DB and .env Meta credentials incomplete "
              "— skipping bootstrap, no customer created")
        return

    try:
        page_info = fetch_meta_page(page_access_token, page_id)
    except HTTPException as e:
        print(f"[BOOTSTRAP] .env Meta credentials failed verification — no customer created: {e.detail}")
        return

    page_name = page_info.get("name")
    meta_page_id = page_id or page_info.get("id")

    customer = models.Customer(
        email=os.getenv("CUSTOMER_EMAIL") or "bootstrap@cuebee.local",
        password=auth.hash_password(os.getenv("CUSTOMER_PASSWORD") or uuid.uuid4().hex),
        name=os.getenv("CUSTOMER_NAME") or "Bootstrap Admin Page",
        phone=os.getenv("CUSTOMER_PHONE"),
        company_name="Bootstrap Company",
        business_type="General",
    )
    db.add(customer)
    db.commit()
    db.refresh(customer)

    page = models.Page(
        customer_id=customer.id,
        page_name=page_name,
        META_APP_ID=app_id,
        META_APP_SECRET=app_secret,
        META_PAGE_ID=meta_page_id,
        META_PAGE_ACCESS_TOKEN=page_access_token,
        META_WEBHOOK_VERIFY_TOKEN=webhook_verify_token,
    )
    db.add(page)
    db.commit()
    db.refresh(page)

    # Best-effort, same as register_customer — doesn't affect bootstrap success.
    subscribe_page_to_webhook(meta_page_id, page_access_token)

    print(f"[BOOTSTRAP] Created customer from .env credentials — page_id={meta_page_id}")


# Disabled per full selective reset — customer creation is now manual via
# POST /authorize/customers. bootstrap_customer_from_env() definition is kept
# in place (unused) in case this auto-bootstrap behavior is wanted again later.
# _bootstrap_db = SessionLocal()
# try:
#     bootstrap_customer_from_env(_bootstrap_db)
# finally:
#     _bootstrap_db.close()
print("[BOOTSTRAP] Disabled — customer creation is manual via POST /authorize/customers")

_seed_db = SessionLocal()
try:
    intent.seed_static_phrases(_seed_db)
finally:
    _seed_db.close()


def send_meta_message(page_id: str, access_token: str, recipient_psid: str, text: str) -> dict:
    """Send a text message from the page to a person (Send API). Uses
    messaging_type RESPONSE (valid within the 24-hour window)."""
    url = f"https://graph.facebook.com/v25.0/{page_id}/messages"
    payload = {"recipient": {"id": recipient_psid}, "messaging_type": "RESPONSE", "message": {"text": text}}
    try:
        with httpx.Client(timeout=15) as client:
            resp = client.post(url, params={"access_token": access_token}, json=payload)
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail=f"Could not reach Meta (Facebook). ({e})")
    if resp.status_code != 200:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Could not send the message — {_meta_error_message(resp)}")
    return resp.json()


def _valid_webhook_signature(raw: bytes, signature_header: str) -> bool:
    app_secret = os.getenv("META_APP_SECRET")
    if not app_secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw, hashlib.sha256).hexdigest()
    provided = signature_header.split("=", 1)[1]
    return hmac.compare_digest(expected, provided)


# HEALTH CHECK
@app.get("/health")
def health_check():
    return {"status": "ok"}


# ================= CACHE STATS (Admin) =================


# ================= CUSTOMER ENDPOINTS =================
@app.post("/api/login")
def customer_login(credentials: schemas.CustomerLogin, db: Session = Depends(get_db)):
    customer = db.query(models.Customer).filter(models.Customer.email == credentials.email).first()
    if not customer or not auth.verify_password(credentials.password, customer.password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password.")
    # Clear customer's cache on login (fresh start)
    cache.clear_customer_cache(str(customer.id))
    access_token = auth.create_access_token({"email": customer.email, "type": "customer"})
    return {"access_token": access_token, "token_type": "bearer"}


@app.get("/api/dashboard")
def customer_dashboard(customer: models.Customer = Depends(auth.get_current_customer), db: Session = Depends(get_db)):
    pages = db.query(models.Page).filter(models.Page.customer_id == customer.id).all()
    return {
        "customer": {
            "id": customer.id,
            "email": customer.email,
            "name": customer.name,
            "phone": customer.phone,
            "company_name": customer.company_name,
            "business_type": customer.business_type,
        },
        "meta_status": "Successfully connected to Meta" if pages else "No Meta page connected",
        "pages": [{"page_id": p.id, "page_name": p.page_name, "META_PAGE_ID": p.META_PAGE_ID, "connected": True} for p in pages],
    }


# --- System/Service Control Settings (/api/settings) ---
@app.get("/api/settings", response_model=schemas.SettingsResponse)
def get_settings(customer: models.Customer = Depends(auth.get_current_customer)):
    """Get system control settings: active status, schedule, AI settings, rate limits, timezone."""
    return customer


@app.put("/api/settings", response_model=schemas.SettingsResponse)
def update_settings(
    data: schemas.SettingsUpdate,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Update system control settings (active/inactive, schedule, timeouts, etc.)"""
    for field, value in data.model_dump().items():
        if value is not None:
            setattr(customer, field, value)
    db.commit()
    db.refresh(customer)
    return customer


# --- Page/Contact Information (/api/page-info) ---
@app.get("/api/page-info", response_model=schemas.PageInfoResponse)
def get_page_info(customer: models.Customer = Depends(auth.get_current_customer)):
    """Get page/contact details: owner name, phone, email, social media."""
    return customer


@app.put("/api/page-info", response_model=schemas.PageInfoResponse)
def update_page_info(
    data: schemas.PageInfoUpdate,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Update page/contact information (owner details, social media links, etc.)"""
    for field, value in data.model_dump().items():
        if value is not None:
            setattr(customer, field, value)
    db.commit()
    db.refresh(customer)
    return customer


# --- Business/Storefront Information (/api/business-info) ---
@app.get("/api/business-info", response_model=schemas.BusinessInfoResponse)
def get_business_info(customer: models.Customer = Depends(auth.get_current_customer)):
    """Get business/storefront info: hours, delivery, payment, address, policy, catalog summary."""
    return customer


@app.put("/api/business-info", response_model=schemas.BusinessInfoResponse)
def update_business_info(
    data: schemas.BusinessInfoUpdate,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Update business/storefront information (delivery, payment, hours, policy, etc.)"""
    for field, value in data.model_dump().items():
        if value is not None:
            setattr(customer, field, value)
    db.commit()
    db.refresh(customer)
    return customer


# --- Analytics/Usage Statistics (/api/analytics) ---
@app.get("/api/analytics", response_model=schemas.AnalyticsResponse)
def get_analytics(customer: models.Customer = Depends(auth.get_current_customer)):
    """Get usage analytics and statistics. [FUTURE IMPLEMENTATION]

    Currently shows roadmap of what will be tracked in Phase 2.
    """
    return {
        "status": "coming_soon",
        "message": "Analytics dashboard coming in Phase 2",
        "roadmap": {
            "phase_1_completed": {
                "business_info": "Full business info storage & LLM-based answering",
                "system_control": "Master switch, weekly schedule, AI settings",
                "contact_management": "Page details, owner info, social media"
            },
            "phase_2_analytics": {
                "total_messages_received": "Count of all messages per timeframe",
                "total_customers": "Unique customer profiles",
                "messages_by_intent": {
                    "business_info": "Questions about business info answered",
                    "product_search": "Product search queries processed",
                    "general_chat": "General greetings and small talk"
                },
                "response_metrics": {
                    "avg_response_time_ms": "Average LLM response time",
                    "cache_hit_rate": "Percentage of cached vs LLM responses",
                    "uptime_percentage": "System availability"
                },
                "customer_insights": {
                    "active_users_30d": "Customers active in last 30 days",
                    "repeat_customers": "Customers with multiple interactions",
                    "peak_hours": "When customers interact most"
                },
                "ai_performance": {
                    "intent_classification_accuracy": "Percentage of correctly classified intents",
                    "llm_cost_savings": "Money saved by using structured data vs LLM",
                    "cache_savings": "API calls saved from caching"
                }
            },
            "phase_3_optimization": {
                "ai_tuning": "Fine-tune LLM prompts based on performance",
                "automation_rules": "Auto-respond to common queries",
                "customer_segmentation": "Different responses for different customer types",
                "export_reports": "PDF/CSV analytics reports"
            }
        }
    }


# --- Customer messaging (in-memory, no DB) ---
@app.get("/api/messages")
def list_messages(customer: models.Customer = Depends(auth.get_current_customer), db: Session = Depends(get_db)):
    # Show messages received on THIS customer's page(s), newest first.
    my_page_ids = {p.META_PAGE_ID for p in db.query(models.Page).filter(models.Page.customer_id == customer.id).all()}
    mine = [m for m in RECENT_MESSAGES if m["page_id"] in my_page_ids]
    return {"count": len(mine), "messages": list(reversed(mine))}


@app.post("/api/messages")
def send_message(data: schemas.SendMessage, customer: models.Customer = Depends(auth.get_current_customer), db: Session = Depends(get_db)):
    page = db.query(models.Page).filter(models.Page.customer_id == customer.id).first()
    if not page:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No Facebook page is connected to your account.")
    result = send_meta_message(page.META_PAGE_ID, page.META_PAGE_ACCESS_TOKEN, data.recipient_psid, data.text)
    return {"status": "success", "sent_to": data.recipient_psid, "text": data.text, "meta_response": result}


# ================= ORDER MANAGEMENT (Block C — business owner) =================
# The business owner (CustomerBearer JWT) lists and acts on the orders their
# Messenger customers placed via Block B's checkout flow. Every endpoint scopes
# strictly to the logged-in business through CustomerProfile.business_customer_id
# and 404s on anything owned by a different business (never leaks existence).
#
# Customer notifications are sent with messenger.send_text_message() — the SAME
# non-raising sender the webhook flow uses, so a Send API failure (e.g. an
# expired token or, in tests, a synthetic PSID) logs [SEND ERROR] but never rolls
# back the status change the owner just made. The order/profile write is always
# committed BEFORE the send for exactly this reason.

ORDER_CONFIRMED_REPLY = (
    "আপনার পেমেন্ট নিশ্চিত হয়েছে! ✅\n"
    "{product_name} - আপনার অর্ডার প্রসেস করা হচ্ছে। ধন্যবাদ আমাদের সাথে থাকার জন্য! 😊"
)
ORDER_SPAM_REPLY = (
    "দুঃখিত, আপনার প্রদত্ত তথ্য যাচাই করা যায়নি। 😔 "
    "দয়া করে সঠিক তথ্য দিয়ে আবার অর্ডার ফর্মটি পূরণ করুন।"
)
# trust_score at or below this after a spam penalty auto-mutes the customer —
# same effect as a manual Block, per the original Block B/C design.
TRUST_AUTO_DISABLE_THRESHOLD = Decimal("-3")


def _serialize_order(order: models.Order, profile: models.CustomerProfile) -> dict:
    """Flatten an (Order, CustomerProfile) pair into the OrderResponse shape."""
    items = [
        {
            "product_name": oi.product_name,
            "price": oi.price,
            "quantity": oi.quantity,
        }
        for oi in order.items
    ]
    return {
        "id": order.id,
        "customer_profile_id": order.customer_profile_id,
        "customer_psid": profile.psid,
        "customer_name": profile.name,
        "customer_phone": profile.phone,
        "customer_address": profile.address,
        "items": items,
        "total_price": order.total_price,
        "delivery_zone": order.delivery_zone,
        "delivery_charge": order.delivery_charge,
        "transaction_id": order.transaction_id,
        "status": order.status,
        "trust_score": profile.trust_score,
        "created_at": order.created_at,
        "updated_at": order.updated_at,
    }


def _get_owned_order(db: Session, order_id: int, customer_id):
    """Return (Order, CustomerProfile) for an order owned by this business, or
    None if the order doesn't exist OR its profile belongs to a different
    business. The caller turns either case into a 404 so existence never leaks."""
    return (
        db.query(models.Order, models.CustomerProfile)
        .join(models.CustomerProfile, models.Order.customer_profile_id == models.CustomerProfile.id)
        .filter(
            models.Order.id == order_id,
            models.CustomerProfile.business_customer_id == customer_id,
        )
        .first()
    )


def _resolve_page(db: Session, customer_id):
    """The business's Page row — holds the Meta creds needed to message the
    end-customer. messenger.py resolves the same row by META_PAGE_ID; here we
    start from the authenticated business, so we resolve by customer_id."""
    return db.query(models.Page).filter(models.Page.customer_id == customer_id).first()


@app.get("/api/orders", response_model=schemas.OrderListResponse)
def list_orders(
    status_filter: str | None = Query(None, alias="status"),
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """List this business's orders (optionally filtered by status), newest first.
    Scoped to the logged-in business only — another business's orders never appear."""
    q = (
        db.query(models.Order, models.CustomerProfile)
        .join(models.CustomerProfile, models.Order.customer_profile_id == models.CustomerProfile.id)
        .filter(models.CustomerProfile.business_customer_id == customer.id)
    )
    if status_filter:
        q = q.filter(models.Order.status == status_filter)
    rows = q.order_by(models.Order.created_at.desc()).all()
    orders = [_serialize_order(o, p) for o, p in rows]
    return {"count": len(orders), "orders": orders}


@app.post("/api/orders/{order_id}/confirm", response_model=schemas.OrderResponse)
async def confirm_order(
    order_id: int,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Verify payment: pending -> confirmed, then notify the end-customer.

    If is_stock_management_active=True, enforce transactional stock deduction
    with row-level locking (SELECT ... FOR UPDATE). If stock insufficient,
    abort and return out-of-stock error.
    """
    row = _get_owned_order(db, order_id, customer.id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    order, profile = row

    if order.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only pending orders can be confirmed, current status: {order.status}",
        )

    # Fetch merchant's stock management setting
    merchant = db.query(models.Customer).filter(models.Customer.id == customer.id).first()
    is_stock_management_active = merchant and merchant.is_stock_management_active

    # If stock management is active, validate and deduct stock transactionally
    if is_stock_management_active:
        try:
            # Begin explicit transaction with row-level locking
            for order_item in order.items:
                if order_item.product_id:
                    # Row-level lock: SELECT ... FOR UPDATE
                    locked_product = (
                        db.query(models.Product)
                        .filter(models.Product.id == order_item.product_id)
                        .with_for_update()
                        .first()
                    )

                    if not locked_product:
                        db.rollback()
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"Product not found for order item"
                        )

                    # Check stock availability
                    if locked_product.stock < order_item.quantity:
                        db.rollback()
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Insufficient stock for {locked_product.product_name}. "
                                   f"Available: {locked_product.stock}, Requested: {order_item.quantity}"
                        )

                    # Deduct stock
                    locked_product.stock -= order_item.quantity
                    db.add(locked_product)

            # All items validated and stock deducted, proceed with order confirmation
            order.status = "confirmed"
            order.updated_at = datetime.utcnow()
            db.commit()
            print(f"[ORDER] Stock deduction confirmed for order_id={order.id} psid={profile.psid}", flush=True)

        except HTTPException:
            # Re-raise HTTP exceptions as-is
            raise
        except Exception as e:
            db.rollback()
            print(f"[ORDER ERROR] Stock deduction failed for order_id={order.id}: {e}", flush=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Order confirmation failed: {str(e)}"
            )
    else:
        # Stock management disabled: proceed without stock checks
        order.status = "confirmed"
        order.updated_at = datetime.utcnow()
        db.commit()

    db.refresh(order)

    # Notify the customer (committed above, so a Send failure can't undo the confirm).
    page = _resolve_page(db, customer.id)
    if page:
        reply = ORDER_CONFIRMED_REPLY.format(product_name=order.product_name)
        await send_text_message(profile.psid, reply, page.META_PAGE_ID, page.META_PAGE_ACCESS_TOKEN)
        print(f"[ORDER] Confirmed order_id={order.id} psid={profile.psid} — customer notified", flush=True)
    else:
        print(f"[ORDER] Confirmed order_id={order.id} psid={profile.psid} — no Page connected, customer NOT notified", flush=True)

    return _serialize_order(order, profile)


@app.post("/api/orders/{order_id}/spam", response_model=schemas.OrderResponse)
async def spam_order(
    order_id: int,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Reject as spam/unverified: pending -> rejected, dock trust_score by 1,
    auto-mute at <= -3, and (unless muted) let the customer resubmit.

    Resubmission (Approach B): the rejected order is kept as a permanent audit
    record; a FRESH draft Order with the same product snapshot is created and the
    session is flipped back to phase="checkout". _handle_checkout_flow only acts
    on a *draft* (via _get_active_draft_order), so re-pointing at a brand-new
    draft is the only reset that composes with Block B's existing logic — resetting
    phase on the now-rejected order would leave _handle_checkout_flow with no draft
    to attach the customer's next form reply to."""
    row = _get_owned_order(db, order_id, customer.id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    order, profile = row

    if order.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only pending orders can be rejected, current status: {order.status}",
        )

    order.status = "rejected"
    order.updated_at = datetime.utcnow()

    current = Decimal(str(profile.trust_score if profile.trust_score is not None else 0))
    profile.trust_score = current - Decimal("1")

    # Auto-mute on crossing the threshold — log only the actual enabled->disabled
    # transition (a further spam on an already-muted profile shouldn't re-log it).
    was_enabled = bool(profile.bot_enabled)
    if was_enabled and profile.trust_score <= TRUST_AUTO_DISABLE_THRESHOLD:
        profile.bot_enabled = False
        print(f"[TRUST] Auto-disabled bot for psid={profile.psid} — trust_score reached {profile.trust_score}", flush=True)

    db.commit()
    db.refresh(order)
    db.refresh(profile)

    # Only wire up resubmission + notify while the customer is still enabled. If
    # they were just auto-muted (or were already muted), no fresh draft, no message.
    if profile.bot_enabled:
        fresh_draft = models.Order(
            customer_profile_id=profile.id,
            product_id=order.product_id,
            product_name=order.product_name,   # same snapshot as the rejected order
            price=order.price,
            status="draft",
        )
        db.add(fresh_draft)

        page = _resolve_page(db, customer.id)
        if page:
            session_row = (
                db.query(models.ConversationSession)
                .filter(
                    models.ConversationSession.psid == profile.psid,
                    models.ConversationSession.page_id == page.META_PAGE_ID,
                )
                .first()
            )
            if session_row:
                session_row.phase = "checkout"
                session_row.awaiting_cancel_confirmation = False
        db.commit()

        if page:
            await send_text_message(profile.psid, ORDER_SPAM_REPLY, page.META_PAGE_ID, page.META_PAGE_ACCESS_TOKEN)

    print(
        f"[ORDER] Rejected (spam) order_id={order.id} psid={profile.psid} "
        f"new_trust_score={profile.trust_score} bot_enabled={profile.bot_enabled}",
        flush=True,
    )
    return _serialize_order(order, profile)


@app.post("/api/orders/{order_id}/block", response_model=schemas.OrderResponse)
def block_order(
    order_id: int,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Manual override: immediately mute this customer (bot_enabled=False),
    regardless of trust_score, and reject this order. No message is sent — a
    blocked customer gets no further contact."""
    row = _get_owned_order(db, order_id, customer.id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    order, profile = row

    profile.bot_enabled = False
    order.status = "rejected"
    order.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(order)
    db.refresh(profile)

    print(f"[TRUST] Manually blocked psid={profile.psid} by business owner — bot_enabled=False", flush=True)
    return _serialize_order(order, profile)


@app.delete("/api/orders/{order_id}")
def delete_order(
    order_id: int,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Permanently delete an order row (data hygiene — removing test/duplicate/
    spam-cluttered rows). Does NOT touch the CustomerProfile or its trust_score:
    deleting a record is not a trust judgment (those come only from spam/block)."""
    row = _get_owned_order(db, order_id, customer.id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    order, _profile = row

    db.delete(order)
    db.commit()
    print(f"[ORDER] Deleted order_id={order_id}", flush=True)
    return {"deleted_order_id": order_id, "status": "deleted"}


@app.get("/api/customer-profiles")
def list_customer_profiles(
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """List every end-customer who has messaged this business (profiles are
    created eagerly on first contact in Block B), with their trust standing and
    order count — so the owner can see/manage all customers, not just those with
    orders."""
    profiles = (
        db.query(models.CustomerProfile)
        .filter(models.CustomerProfile.business_customer_id == customer.id)
        .order_by(models.CustomerProfile.id)
        .all()
    )
    result = []
    for p in profiles:
        order_count = db.query(models.Order).filter(models.Order.customer_profile_id == p.id).count()
        result.append({
            "id": p.id,
            "psid": p.psid,
            "name": p.name,
            "phone": p.phone,
            "trust_score": p.trust_score,
            "bot_enabled": p.bot_enabled,
            "order_count": order_count,
        })
    return {"count": len(result), "customer_profiles": result}


@app.post("/api/customer-profiles/{profile_id}/reset")
def reset_customer_profile(
    profile_id: int,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Owner-only recovery for a muted/penalized customer — the only path back
    from bot_enabled=False (there is no auto-recovery by design). Resets
    trust_score to 0 and re-enables the bot."""
    profile = (
        db.query(models.CustomerProfile)
        .filter(
            models.CustomerProfile.id == profile_id,
            models.CustomerProfile.business_customer_id == customer.id,
        )
        .first()
    )
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer profile not found")

    profile.trust_score = 0
    profile.bot_enabled = True
    db.commit()
    db.refresh(profile)

    print(f"[TRUST] Manually reset psid={profile.psid} by business owner — trust_score=0, bot_enabled=True", flush=True)
    return {
        "id": profile.id,
        "psid": profile.psid,
        "trust_score": profile.trust_score,
        "bot_enabled": profile.bot_enabled,
    }


@app.get("/api/cart/{profile_id}")
def get_cart(
    profile_id: int,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Get the active (non-expired) cart for a customer profile. Ownership check ensures
    the profile belongs to the logged-in business."""
    profile = (
        db.query(models.CustomerProfile)
        .filter(
            models.CustomerProfile.id == profile_id,
            models.CustomerProfile.business_customer_id == customer.id,
        )
        .first()
    )
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer profile not found")

    cart = (
        db.query(models.Cart)
        .filter(models.Cart.customer_profile_id == profile_id)
        .first()
    )

    if not cart:
        return {"cart": None, "message": "No active cart"}

    cutoff = datetime.utcnow() - timedelta(hours=12)
    if cart.last_item_added_at < cutoff:
        db.query(models.CartItem).filter(models.CartItem.cart_id == cart.id).delete()
        db.delete(cart)
        db.commit()
        return {"cart": None, "message": "No active cart"}

    items = db.query(models.CartItem).filter(models.CartItem.cart_id == cart.id).all()
    item_list = [
        {
            "id": item.id,
            "product_id": item.product_id,
            "product_name": item.product_name,
            "price": float(item.price),
            "quantity": item.quantity,
            "line_total": float(item.price * item.quantity),
        }
        for item in items
    ]
    grand_total = sum(float(item.price * item.quantity) for item in items)

    return {
        "cart": {
            "id": cart.id,
            "customer_profile_id": cart.customer_profile_id,
            "items": item_list,
            "item_count": len(item_list),
            "grand_total": grand_total,
            "last_item_added_at": cart.last_item_added_at,
        },
        "message": "Active cart",
    }


# ================= PRODUCT INGEST (customer only) =================
def _to_native(value):
    """Convert pandas/numpy scalars to plain JSON-serializable Python types."""
    if pd.isna(value):
        return None
    if hasattr(value, "item"):
        return value.item()
    return value


def _to_decimal(value) -> Decimal:
    try:
        return Decimal(ingest.convert_bangla_digits(value).strip())
    except Exception:
        return Decimal("0")


def _to_int(value) -> int:
    try:
        return int(float(ingest.convert_bangla_digits(value).strip()))
    except Exception:
        return 0


def _to_optional_decimal(value) -> Decimal | None:
    if value is None:
        return None
    number = ingest.parse_number(value)
    return Decimal(str(number)) if number is not None else None


def _merge_product_schema(db: Session, customer_id, category_fields: dict):
    """UPSERT the customer's ProductSchema, unioning new category/fields into
    whatever schema already exists — never wipes categories from earlier uploads."""
    existing = db.query(models.ProductSchema).filter(models.ProductSchema.customer_id == customer_id).first()
    schema_data = dict(existing.schema) if existing and existing.schema else {}

    for category, fields in category_fields.items():
        current_fields = schema_data.get(category, {}).get("fields", [])
        merged_fields = list(current_fields)
        seen = {f.lower() for f in merged_fields if isinstance(f, str)}
        for field in fields:
            key = field.lower() if isinstance(field, str) else field
            if key not in seen:
                merged_fields.append(field)
                seen.add(key)
        schema_data[category] = {"fields": merged_fields}

    if existing:
        existing.schema = schema_data
        existing.updated_at = datetime.utcnow()
    else:
        db.add(models.ProductSchema(customer_id=customer_id, schema=schema_data))
    db.commit()


def process_upload(job_id: int, customer_id, rows: list[dict], column_map: dict):
    """Background task: normalize (Azure gpt-4o) + embed (OpenAI) + store, in
    batches, then merge the per-category field schema. Runs in its own DB session."""
    db = SessionLocal()
    try:
        job = db.query(models.UploadJob).filter(models.UploadJob.id == job_id).first()
        job.status = "processing"
        db.commit()

        category_fields = {}  # category -> ordered list of field names seen this upload

        for start in range(0, len(rows), NORMALIZE_BATCH_SIZE):
            batch = rows[start:start + NORMALIZE_BATCH_SIZE]
            prepared = []
            for row in batch:
                attributes = {
                    k: _to_native(v) for k, v in row.items()
                    if k not in column_map.values() and pd.notna(v)
                }
                # Preserve original casing exactly as provided by client to safeguard
                # against Unicode/UTF-8 corruption when handling mixed Bengali and ASCII.
                # Database-level SQL operations and LLM instructions handle case-insensitive
                # matching safely without lowercasing at Python level.
                prepared.append({
                    "product_name": _to_native(row.get(column_map["product_name"])),
                    "category": _to_native(row.get(column_map["category"])),
                    "price": _to_native(row.get(column_map["price"])),
                    "stock": _to_native(row.get(column_map["stock"])),
                    "description": _to_native(row.get(column_map["description"])),
                    "post_link": _to_native(row.get(column_map["post_link"])),
                    "attributes": attributes,
                })

            # STEP 1+2 (MERGED): Normalize + Enrich in single gpt-4o call
            # Replaces two separate API calls (normalize_batch + enrich_batch) with one
            merged = data_enrichment_merged.normalize_and_enrich_batch(prepared)

            # STEP 3: Create combined search text from original + enrichment
            search_texts = [ingest.create_combined_search_text(m) for m in merged]

            # STEP 4: Generate embeddings for combined search text
            embeddings = ingest.embed_texts(search_texts)

            discount_col = column_map.get("discount_price")

            for original_row, original, merged_row, vector in zip(batch, prepared, merged, embeddings):
                # product_name/category/description/attributes are ALWAYS the seller's original
                # values, verbatim — never the LLM's rewritten echo. gpt-4o's "typo fix only"
                # instruction isn't reliable in practice (observed it silently altering Bangla
                # word forms/spellings on ~9% of rows in testing), so the LLM's output for these
                # fields is discarded entirely. The LLM is used ONLY to produce search_text (the
                # bilingual, enriched string that gets embedded) and enriched_metadata (semantic
                # synonyms, translations, Banglish variants) — that's the "normalization for
                # information grab" step; it never touches the stored catalog values.
                category_name = str(original["category"] or "").strip()
                attributes = original["attributes"]
                discount_price = _to_optional_decimal(_to_native(original_row.get(discount_col))) if discount_col else None
                enriched_metadata = merged_row.get("enriched_metadata") or {}

                db.add(models.Product(
                    customer_id=customer_id,
                    product_name=str(original["product_name"] or "").strip(),
                    category=category_name,
                    # price/stock always come from OUR deterministic parse of the original CSV
                    # value, never the LLM's echoed number — an LLM can occasionally mangle
                    # numerals (esp. Bangla-digit ones) even when asked only to "clean" them.
                    price=_to_decimal(original["price"]),
                    discount_price=discount_price,
                    stock=_to_int(original["stock"]),
                    description=str(original["description"] or "").strip(),
                    post_link=str(original["post_link"] or "").strip(),
                    attributes=attributes,
                    search_text=merged_row.get("search_text") or "",
                    embedding=vector,
                    enriched_metadata=enriched_metadata,
                    # Model version tracking for audit trail and reproducibility
                    llm_model_used="gpt-4o",  # Merged normalize+enrich call uses gpt-4o
                    embedding_model_used="text-embedding-3-large",
                    # New uploads default to pending_review (must be approved by admin)
                    status="pending_review",
                    version=0,  # Optimistic locking version starts at 0
                ))

                fields = category_fields.setdefault(category_name, ["price", "stock", "description"])
                for key in attributes.keys():
                    if key not in fields:
                        fields.append(key)

            job.processed = min(job.processed + len(batch), job.total)
            db.commit()

        _merge_product_schema(db, customer_id, category_fields)
        intent.generate_catalog_summary(db, customer_id)
        job.status = "done"
        db.commit()
    except Exception as e:
        db.rollback()
        job = db.query(models.UploadJob).filter(models.UploadJob.id == job_id).first()
        if job:
            job.status = "failed"
            job.error = str(e)
            db.commit()
        print(f"[UPLOAD ERROR] job={job_id} {e}", flush=True)
    finally:
        db.close()


@app.post("/api/products/upload")
async def upload_products(
    file: UploadFile = File(...),
    background_tasks: BackgroundTasks = None,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    raw = await file.read()
    try:
        df = pd.read_csv(io.BytesIO(raw))
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Could not parse CSV file: {e}")

    # Blank rows are dropped before anything else — not counted as errors, and row
    # numbers in validation errors are 1-indexed from here on (row 1 = first product
    # row after the header), matching what the seller sees in their spreadsheet.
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
        # Full reject: no UploadJob, no LLM call, nothing touches the products table.
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content=validation)

    total = len(df)
    job = models.UploadJob(customer_id=customer.id, status="pending", total=total, processed=0)
    db.add(job)
    db.commit()
    db.refresh(job)

    required_column_map = {col: column_map[col] for col in REQUIRED_PRODUCT_COLUMNS}
    if "discount_price" in column_map:
        required_column_map["discount_price"] = column_map["discount_price"]
    background_tasks.add_task(process_upload, job.id, customer.id, df.to_dict(orient="records"), required_column_map)

    return {"job_id": job.id, "total_rows": total}


@app.get("/api/products/upload-status/{job_id}", response_model=schemas.UploadJobResponse)
def upload_status(job_id: int, customer: models.Customer = Depends(auth.get_current_customer), db: Session = Depends(get_db)):
    job = db.query(models.UploadJob).filter(
        models.UploadJob.id == job_id, models.UploadJob.customer_id == customer.id
    ).first()
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload job not found")
    return job


@app.post("/api/search")
@rate_limiting.limiter.limit(f"{rate_limiting.SEARCH_RATE_LIMIT_PER_CUSTOMER}/minute")
@rate_limiting.limiter.limit(f"{rate_limiting.SEARCH_RATE_LIMIT_PER_IP}/minute")
async def search_products(
    request: Request,
    query: str,
    category: Optional[str] = None,
    limit: int = 5,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Enterprise Hybrid Search with RRF, Cross-Encoder & Paid LLM Reranking.

    Rate limited to prevent abuse:
      - Per customer: {SEARCH_RATE_LIMIT_PER_CUSTOMER} requests/minute (configurable via SEARCH_RATE_LIMIT_PER_CUSTOMER)
      - Per IP: {SEARCH_RATE_LIMIT_PER_IP} requests/minute (configurable via SEARCH_RATE_LIMIT_PER_IP)

    Returns: Hybrid search results with relevance scores and match tiers.
    """
    if not query or not query.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Query cannot be empty"
        )

    result = await hybrid_search.search_products_hybrid(
        db=db,
        customer_id=customer.id,
        query=query,
        category=category,
        limit=limit,
        enable_paid_llm_reranking=True
    )

    return result


@app.get("/api/inventory/snapshot")
def get_inventory_snapshot(
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Get current inventory snapshot for the customer's products."""
    return inventory.get_inventory_snapshot(db, customer.id)


@app.post("/api/inventory/adjust/{product_id}")
def adjust_stock_manual(
    product_id: str,
    new_stock: int,
    reason: str = "manual_adjustment",
    admin: models.Admin = Depends(auth.get_current_admin),
    db: Session = Depends(get_db),
):
    """Manual stock adjustment (admin only)."""
    success, message = inventory.update_stock_manually(db, product_id, new_stock, reason)
    if not success:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=message)
    return {"success": True, "message": message}


@app.get("/api/products", response_model=list[schemas.ProductResponse])
def list_products(
    skip: int = 0,
    limit: int = 50,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    # Product.id is a UUID (v4, random) — it no longer reflects insertion order the
    # way the old auto-increment int did, so ordering must switch to created_at.
    # created_at alone isn't guaranteed unique (rows in the same upload batch can
    # share a timestamp), so id is kept as a secondary sort key purely to make
    # pagination deterministic/stable across pages, not for chronological meaning.
    # Only return approved products (those not in pending_review or rejected status).
    return (
        db.query(models.Product)
        .filter(
            models.Product.customer_id == customer.id,
            models.Product.status == "approved"  # Only approved products visible to customers
        )
        .order_by(models.Product.created_at, models.Product.id)
        .offset(skip)
        .limit(limit)
        .all()
    )


@app.delete("/api/products/{product_id}")
def delete_product(
    product_id: uuid.UUID,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    product = (
        db.query(models.Product)
        .filter(models.Product.id == product_id, models.Product.customer_id == customer.id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    category = product.category
    db.delete(product)

    # If this was the last product in this category, drop the category from the
    # customer's schema too — schema entries should only exist while at least one
    # product backs them.
    remaining = (
        db.query(models.Product)
        .filter(
            models.Product.customer_id == customer.id,
            models.Product.category == category,
            models.Product.id != product_id,
        )
        .count()
    )
    category_removed = False
    if remaining == 0:
        schema_row = db.query(models.ProductSchema).filter(models.ProductSchema.customer_id == customer.id).first()
        if schema_row and schema_row.schema and category in schema_row.schema:
            schema_data = dict(schema_row.schema)
            del schema_data[category]
            schema_row.schema = schema_data
            schema_row.updated_at = datetime.utcnow()
            category_removed = True

    db.commit()
    return {
        "status": "success",
        "message": "Product deleted",
        "deleted_product_id": product_id,
        "category": category,
        "category_removed": category_removed,
    }


@app.delete("/api/products")
def delete_all_products(
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    deleted = db.query(models.Product).filter(models.Product.customer_id == customer.id).delete()

    # Clear (not delete) the ProductSchema row so GET /api/schema returns
    # {"schema": {}} rather than 404 after a bulk delete.
    schema_cleared = False
    schema_row = db.query(models.ProductSchema).filter(models.ProductSchema.customer_id == customer.id).first()
    if schema_row:
        schema_row.schema = {}
        schema_row.updated_at = datetime.utcnow()
        schema_cleared = True

    db.commit()
    return {
        "status": "success",
        "message": f"Deleted {deleted} product(s)",
        "deleted_count": deleted,
        "schema_cleared": schema_cleared,
    }


@app.patch("/api/products/{product_id}/price-stock", response_model=schemas.ProductResponse)
def update_product_price_stock(
    product_id: uuid.UUID,
    update: schemas.PriceStockUpdate,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """[CUSTOMER] Lightweight price/stock-only update (no LLM, no embeddings).

    ONLY updates price and/or stock columns directly in the database.
    NEVER triggers normalize, enrich, or embedding generation.
    NEVER modifies search_text, embedding, or enriched_metadata.
    Uses optimistic locking for concurrent updates (version-based, automatic retry).

    Input:
      - price: optional number >= 0
      - stock: optional integer >= 0

    Returns: Updated product record (including new version)

    Note: This endpoint uses optimistic locking with retry for stock updates.
    If high contention occurs, returns 429 (Too Many Requests) suggesting retry.
    """
    if update.price is None and update.stock is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one of 'price' or 'stock' must be provided"
        )

    max_retries = 3
    for attempt in range(max_retries):
        try:
            # Step 1: Find product (customer-scoped, must be approved to update)
            product = (
                db.query(models.Product)
                .filter(
                    models.Product.id == product_id,
                    models.Product.customer_id == customer.id,
                    models.Product.status == "approved"  # Only approved products can be updated
                )
                .first()
            )

            if not product:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Product not found or not approved for editing"
                )

            current_version = product.version
            new_price = update.price if update.price is not None else product.price
            new_stock = update.stock if update.stock is not None else product.stock

            # Step 2: Attempt optimistic update with version check
            rows_updated = (
                db.query(models.Product)
                .filter(
                    models.Product.id == product_id,
                    models.Product.version == current_version
                )
                .update({
                    models.Product.price: new_price,
                    models.Product.stock: new_stock,
                    models.Product.version: current_version + 1,
                    models.Product.updated_at: datetime.utcnow()
                })
            )
            db.commit()

            # Step 3: Check if update succeeded
            if rows_updated == 1:
                # Fetch updated product to return
                updated_product = (
                    db.query(models.Product)
                    .filter(models.Product.id == product_id)
                    .first()
                )
                print(
                    f"[PRICE_STOCK_UPDATE] Product {product_id}: "
                    f"price={updated_product.price}, stock={updated_product.stock}, "
                    f"version={updated_product.version}",
                    flush=True
                )
                return updated_product

            # Step 4: Conflict detected (rows_updated == 0), retry
            db.rollback()
            if attempt < max_retries - 1:
                time.sleep((10 + random.randint(0, 40)) / 1000.0)  # 10-50ms backoff

        except Exception as e:
            db.rollback()
            print(f"[PRICE_STOCK_UPDATE] Error: {e}", flush=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to update product: {str(e)}"
            )

    # All retries exhausted
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Product is under high contention. Please retry your update."
    )


@app.get("/api/product-schema-template")
def get_product_schema_template():
    """PUBLIC endpoint: Returns the required CSV columns for product uploads.

    No authentication required — use this to see what columns are needed
    before uploading your product CSV file.
    """
    return {
        "status": "success",
        "description": "Required columns for product CSV upload",
        "required_columns": [
            "product_name",
            "category",
            "price",
            "stock",
            "description"
        ],
        "optional_columns": [
            "discount_price",
            "post_link"
        ],
        "extra_columns": "Any additional columns will be stored in 'attributes' as-is",
        "example": {
            "product_name": "Samsung Galaxy A12",
            "category": "Smartphones",
            "price": "12000",
            "stock": "50",
            "discount_price": "10999",
            "description": "6.5 inch display, 48MP camera, 5000mAh battery",
            "post_link": "https://facebook.com/post/123456"
        }
    }


@app.get("/api/cache/stats")
def get_my_cache_stats(customer: models.Customer = Depends(auth.get_current_customer)):
    """[CUSTOMER] View your search cache statistics.

    Shows hit rate, how many searches are cached, etc.
    Higher hit_rate_percent = fewer API calls = faster & cheaper.
    """
    return cache.get_customer_cache_stats(str(customer.id))


@app.post("/api/cache/clear")
def clear_my_cache(customer: models.Customer = Depends(auth.get_current_customer)):
    """[CUSTOMER] Clear your search cache.

    Use this to start fresh. Next searches will call API (slower, but fresh results).
    """
    cache.clear_customer_cache(str(customer.id))
    return {"status": "cleared", "message": "Your cache has been cleared"}


@app.get("/api/schema", response_model=schemas.SchemaResponse)
def get_schema(customer: models.Customer = Depends(auth.get_current_customer), db: Session = Depends(get_db)):
    schema_row = db.query(models.ProductSchema).filter(models.ProductSchema.customer_id == customer.id).first()
    if not schema_row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No product schema yet — upload products first.")
    return schema_row


# ================= MESSENGER WEBHOOK (public — called by Meta) =================
@app.get("/webhook")
def webhook_verify(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    # Meta calls this once to activate the webhook; echo the challenge if the
    # verify token matches the app's token in .env.
    if hub_mode == "subscribe" and hub_verify_token == os.getenv("META_WEBHOOK_VERIFY_TOKEN"):
        return PlainTextResponse(hub_challenge or "")
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Webhook verification failed")


@app.post("/webhook")
async def webhook_receive(request: Request, background_tasks: BackgroundTasks):
    raw = await request.body()
    if not _valid_webhook_signature(raw, request.headers.get("X-Hub-Signature-256", "")):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid signature")

    # Acknowledge Meta immediately; do the (network-bound) reply work in the
    # background so a slow Graph API call can't trigger a Meta retry storm.
    try:
        data = json.loads(raw or b"{}")
        if data.get("object") == "page":
            for entry in data.get("entry", []):
                page_id = str(entry.get("id"))
                for event in entry.get("messaging", []):
                    sender = (event.get("sender") or {}).get("id")
                    message = event.get("message") or {}
                    text = message.get("text")
                    if sender and text is not None and not message.get("is_echo"):
                        record = {
                            "page_id": page_id,
                            "from_psid": sender,
                            "text": text,
                            "mid": message.get("mid"),
                            "received_at": datetime.utcnow().isoformat() + "Z",
                        }
                        RECENT_MESSAGES.append(record)
                        del RECENT_MESSAGES[:-MAX_RECENT]
                        # Live in docker logs:
                        print(f"📩 Messenger | page={page_id} | from={sender} | text={text!r}", flush=True)

                    background_tasks.add_task(process_messaging_event, event, page_id)
    except Exception as e:
        print(f"[WEBHOOK ERROR] {e}", flush=True)

    return {"status": "ok"}
