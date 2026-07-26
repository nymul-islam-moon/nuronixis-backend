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
from app import models, auth, schemas, ingest, intent, inventory, cache, rate_limiting, truncation
from app import data_enrichment_merged
from app.messenger import process_messaging_event, send_text_message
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

REQUIRED_PRODUCT_COLUMNS = ["product_name", "category", "price", "stock", "description", "post_link"]
NORMALIZE_BATCH_SIZE = 5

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


@app.post("/api/customer/truncate")
def customer_truncate(
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Wipe every product, end-customer chat, cart, order, upload job, and
    conversation session belonging to this customer (across all their pages).
    Keeps the customer account, pages + credentials, business setup, and
    billing history. Catalog summaries clear so next upload regenerates."""
    counts = truncation.wipe_customer_data(db, customer.id)
    cache.clear_customer_cache(str(customer.id))
    return {
        "status": "success",
        "scope": "customer",
        "customer_id": str(customer.id),
        "deleted": counts,
    }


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


def process_upload(job_id: uuid.UUID, customer_id, rows: list[dict], column_map: dict):
    """Background task: normalize (Azure gpt-4o) + embed (OpenAI) + store, in
    batches, then merge the per-category field schema. Runs in its own DB session."""
    _upload_started_at = time.perf_counter()  # SYSTEM_LOG
    system_log("upload", stage="received", job_id=str(job_id), customer_id=str(customer_id),  # SYSTEM_LOG
               rows=len(rows), columns_mapped=list(column_map.keys()))
    db = SessionLocal()
    try:
        job = db.query(models.UploadJob).filter(models.UploadJob.id == job_id).first()
        job.status = "processing"
        db.commit()
        system_log("upload", stage="normalize_start", job_id=str(job_id),  # SYSTEM_LOG
                   batches=(len(rows) + NORMALIZE_BATCH_SIZE - 1) // NORMALIZE_BATCH_SIZE,
                   batch_size=NORMALIZE_BATCH_SIZE)

        for start in range(0, len(rows), NORMALIZE_BATCH_SIZE):
            batch_index = (start // NORMALIZE_BATCH_SIZE) + 1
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

            # STEP 1+2 (MERGED): Normalize + Enrich in single gpt-4o call.
            # Any failure here is fatal for the job — no silent fallbacks (see
            # data_enrichment_merged.normalize_and_enrich_batch). We add batch
            # context so the admin sees exactly where it broke and which rows
            # were already saved.
            try:
                merged = data_enrichment_merged.normalize_and_enrich_batch(prepared)
            except Exception as be:
                inserted_so_far = job.processed or 0
                remaining_start = inserted_so_far + 1
                raise RuntimeError(
                    f"Batch {batch_index} failed (rows {start + 1}-{start + len(batch)} of {len(rows)}): {be}. "
                    f"{inserted_so_far} product(s) already stored; fix the CSV and re-upload rows {remaining_start}-{len(rows)}."
                ) from be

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

                pname = str(original["product_name"] or "").strip()
                # UPSERT — the (customer_id, product_name) unique constraint means
                # a re-upload of the same CSV updates the existing row (fresh
                # enrichment + embedding + latest price/stock) instead of failing
                # the whole job on the first duplicate.
                existing = (
                    db.query(models.Product)
                    .filter(models.Product.customer_id == customer_id,
                            models.Product.product_name == pname)
                    .first()
                )
                # price/stock always come from OUR deterministic parse of the original CSV
                # value, never the LLM's echoed number — an LLM can occasionally mangle
                # numerals (esp. Bangla-digit ones) even when asked only to "clean" them.
                fields = {
                    "customer_id": customer_id,
                    "product_name": pname,
                    "category": category_name,
                    "price": _to_decimal(original["price"]),
                    "discount_price": discount_price,
                    "stock": _to_int(original["stock"]),
                    "description": str(original["description"] or "").strip(),
                    "post_link": str(original["post_link"] or "").strip(),
                    "attributes": attributes,
                    "search_text": merged_row.get("search_text") or "",
                    "embedding": vector,
                    "enriched_metadata": enriched_metadata,
                    "llm_model_used": "gpt-4o",
                    "embedding_model_used": "text-embedding-3-large",
                }
                if existing:
                    for k, v in fields.items():
                        setattr(existing, k, v)
                    existing.version = (existing.version or 0) + 1
                else:
                    fields["version"] = 0
                    db.add(models.Product(**fields))

            job.processed = min(job.processed + len(batch), job.total)
            db.commit()

        system_log("upload", stage="embed_and_insert_done", job_id=str(job_id),  # SYSTEM_LOG
                   processed=job.processed, total=job.total)
        system_log("upload", stage="catalog_summary_start", job_id=str(job_id))  # SYSTEM_LOG
        intent.generate_catalog_summary(db, customer_id)
        job.status = "done"
        db.commit()
        system_log("upload", stage="complete", job_id=str(job_id), result="success",  # SYSTEM_LOG
                   processed=job.processed, total=job.total,
                   total_ms=int((time.perf_counter() - _upload_started_at) * 1000))
    except Exception as e:
        db.rollback()
        job = db.query(models.UploadJob).filter(models.UploadJob.id == job_id).first()
        if job:
            job.status = "failed"
            job.error = str(e)
            db.commit()
        print(f"[UPLOAD ERROR] job={job_id} {e}", flush=True)
        system_log("upload", stage="complete", job_id=str(job_id), result="fail", error=str(e),  # SYSTEM_LOG
                   total_ms=int((time.perf_counter() - _upload_started_at) * 1000))
    finally:
        db.close()


# Product upload moved to admin router — see POST /admin/pages/{page_id}/products/upload
# and GET /admin/upload-status/{job_id} in routers/admin.py.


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
                        # Live in docker logs:
                        print(f"📩 Messenger | page={page_id} | from={sender} | text={text!r}", flush=True)

                    background_tasks.add_task(process_messaging_event, event, page_id)
    except Exception as e:
        print(f"[WEBHOOK ERROR] {e}", flush=True)

    return {"status": "ok"}
