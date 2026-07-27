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
from decimal import Decimal
from datetime import datetime, timedelta
from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.database import engine, get_db, Base, SessionLocal
from app import models, auth, schemas, ingest, intent, inventory, cache, rate_limiting
from app import data_enrichment_merged
from app.messenger import process_messaging_event
from app.meta_utils import fetch_meta_page, subscribe_page_to_webhook, _meta_error_message
from app.routers import admin, page
from app.system_log import SystemLogMiddleware, system_log  # SYSTEM_LOG

load_dotenv()

# pgvector's type needs the extension to exist before create_all runs, since
# some tables have vector(...) columns. pg_trgm backs search.py's Layer-2
# fuzzy match (trigram similarity on product_name).
with engine.connect() as conn:
    conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    conn.commit()

# Schema management: no migration tool. Base.metadata.create_all() creates any
# MISSING tables on startup — it will NOT alter existing ones. See CLAUDE.md for
# the drop-and-recreate procedure when a column needs to change.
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
    admin_name = os.getenv("ADMIN_NAME")

    if not admin_email or not admin_password:
        print("[ADMIN SYNC] .env ADMIN_EMAIL/ADMIN_PASSWORD not set — skipping")
        return

    # Single-operator system: exactly one admin row, seeded from .env.
    existing = db.query(models.Admin).first()
    if existing:
        existing.email = admin_email
        existing.password = auth.hash_password(admin_password)
        if admin_name:
            existing.full_name = admin_name
        db.commit()
        print(f"[ADMIN SYNC] Admin updated from .env — email={admin_email} name={admin_name!r}")
    else:
        new_admin = models.Admin(
            email=admin_email,
            password=auth.hash_password(admin_password),
            full_name=admin_name,
        )
        db.add(new_admin)
        db.commit()
        print(f"[ADMIN SYNC] Admin created from .env — email={admin_email} name={admin_name!r}")


_admin_sync_db = SessionLocal()
try:
    sync_admin_from_env(_admin_sync_db)
finally:
    _admin_sync_db.close()

app = FastAPI(title="CueBeeTest API")

app.add_middleware(SystemLogMiddleware)  # SYSTEM_LOG

# Add rate limiter
app.state.limiter = rate_limiting.limiter
app.add_exception_handler(RateLimitExceeded, rate_limiting.custom_rate_limit_exceeded_handler)

# Include routers
app.include_router(admin.router)  # /admin/* — admin endpoints
app.include_router(page.router)   # /page/* — per-page operator endpoints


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



def _seconds_until_midnight() -> float:
    """Seconds until next local midnight. Uses APP_TIMEZONE env var (default Asia/Dhaka),
    forwarded to the container as TZ so datetime.now() reflects the correct local time."""
    from datetime import datetime as _dt
    now = _dt.now()
    tomorrow_midnight = (now + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return (tomorrow_midnight - now).total_seconds()


async def _subscription_expiry_loop():
    """Nightly midnight sweep: decrement remaining_days on active subs (only when
    llm_enabled=True), expire any that hit 0, activate the next queued sub if one
    exists, then activate any queued subs whose starts_at has arrived."""
    from app.services_admin import subscription_service as _subs

    # Startup catch-up: run a sweep in case the server was down at midnight
    _db = SessionLocal()
    try:
        counts = _subs.midnight_sweep(_db)
        if any(counts.values()):
            print(f"[SUBS SWEEP] startup sweep — {counts}", flush=True)
    finally:
        _db.close()

    # Nightly loop: sleep until next local midnight, then run every 24 h
    while True:
        wait = _seconds_until_midnight()
        print(f"[SUBS SWEEP] next sweep in {int(wait // 3600)}h {int((wait % 3600) // 60)}m.", flush=True)
        await asyncio.sleep(wait)
        _db = SessionLocal()
        try:
            counts = _subs.midnight_sweep(_db)
            print(f"[SUBS SWEEP] midnight sweep done — {counts}", flush=True)
        except Exception as e:
            print(f"[SUBS SWEEP] error during midnight sweep: {e}", flush=True)
        finally:
            _db.close()
        await asyncio.sleep(60)  # small buffer to avoid re-firing in the same minute


@app.on_event("startup")
async def _start_background_schedulers():
    asyncio.create_task(_intent_cache_cleanup_loop())
    asyncio.create_task(_cart_cleanup_loop())
    asyncio.create_task(_subscription_expiry_loop())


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
    if not customer.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is deactivated. Contact admin.")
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
        },
        "meta_status": "Successfully connected to Meta" if pages else "No Meta page connected",
        "pages": [
            {
                "id": p.id,
                "page_name": p.page_name,
                "page_username": p.page_username,  # hand this to the page operator
                "meta_page_id": p.meta_page_id,
                "is_active": p.is_active,
                "is_meta_connected": p.is_meta_connected,
                "llm_enabled": p.llm_enabled,
            }
            for p in pages
        ],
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




# Page-info, business-info, analytics, and messaging endpoints moved to /page/*
# (see app/routers/page.py).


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


def _get_owned_order(db: Session, order_id: uuid.UUID, customer_id):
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


# Order list moved to /page/orders (see routers/page.py).


# All order/customer-profile/cart endpoints moved to /page/* (see routers/page.py).


# Product upload moved to admin router — see POST /admin/pages/{page_id}/products/upload
# and GET /admin/upload-status/{job_id} in routers/admin.py.
# process_upload and helpers (_to_native, _to_decimal, _to_int, _to_optional_decimal)
# moved to app/ingest.py.


# Search endpoint moved to /page/search (see routers/page.py).


# Inventory snapshot moved to /page/inventory/snapshot (see routers/page.py).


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


# Product list/delete/patch endpoints moved to /page/products* (see routers/page.py).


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


# Cache endpoints moved to /page/cache/* (see routers/page.py).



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

                    background_tasks.add_task(process_messaging_event, event, page_id)
    except Exception as e:
        print(f"[WEBHOOK ERROR] {e}", flush=True)

    return {"status": "ok"}
