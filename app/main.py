from fastapi import FastAPI, Depends, HTTPException, status, Request, Query, BackgroundTasks
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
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
from datetime import datetime, timedelta
from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.database import engine, get_db, Base, SessionLocal
from app import models, auth, schemas, cache, rate_limiting
from app.services import ingest, intent, inventory
from app.api_response import ApiErrorResponse, ErrorDetail, ok
from app.services.messenger import process_messaging_event
from app.meta_utils import _meta_error_message
from app.routers import auth_routes, admin, page, admin_server_tier, admin_product_pack, admin_message_pack, admin_page_account, admin_failed_products, admin_adaptive, page_product_upload, admin_product_upload, admin_product_costs, page_products, page_business_profile, job_tracking
from app.system_log import SystemLogMiddleware, system_log  # SYSTEM_LOG

load_dotenv()

# Extensions must exist BEFORE create_all() because some columns declare
# vector(...) types that depend on pgvector. Index creation and every seed
# (admin, fixture data) is handled by app.bootstrap after tables exist.
# See app/bootstrap.py for the full contract.
from app import bootstrap
bootstrap.enable_extensions(engine)

# Schema management: no migration tool. Base.metadata.create_all() creates any
# MISSING tables on startup — it will NOT alter existing ones. See CLAUDE.md
# for the drop-and-recreate procedure when a column needs to change.
# (For a full wipe use: docker compose down -v && docker compose up -d.)
Base.metadata.create_all(bind=engine)

bootstrap.run_startup(engine, SessionLocal)

# In-memory inbox of messages received via the webhook. NOT persisted — cleared
# on restart. Newest appended last; capped to the most recent entries.
RECENT_MESSAGES = []
MAX_RECENT = 200


app = FastAPI(title="CueBeeTest API")

# CORS — allow the admin frontend (and any origin listed in CORS_ORIGINS env var)
_cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:3001").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(SystemLogMiddleware)  # SYSTEM_LOG

# Add rate limiter
app.state.limiter = rate_limiting.limiter
app.add_exception_handler(RateLimitExceeded, rate_limiting.custom_rate_limit_exceeded_handler)

# Include routers
app.include_router(auth_routes.router)        # /api/auth/* — authentication (admin & page login)
app.include_router(admin.router)              # /api/admin/* — admin endpoints
app.include_router(admin_server_tier.router)  # /api/admin/server-access-tiers/*
app.include_router(admin_product_pack.router) # /api/admin/product-packs/*
app.include_router(admin_message_pack.router) # /api/admin/message-packs/*
app.include_router(admin_page_account.router) # /api/admin/pages/{id}/account, /purchases, /costs
app.include_router(admin_failed_products.router) # /api/admin/pages/{id}/failed-products
app.include_router(admin_adaptive.router)     # /api/admin/adaptive/* — tier/status/reprocess
app.include_router(page.router)               # /api/page/* — per-page operator endpoints
app.include_router(page_business_profile.router)  # /api/page/business-info/* — business profile management
app.include_router(page_product_upload.router)    # /api/page/uploads/* — page owner product submission
app.include_router(admin_product_upload.router)   # /api/admin/product-uploads/* — admin review & approval
app.include_router(admin_product_costs.router)    # /api/admin/pages/{id}/products/* — products with costs (admin only)
app.include_router(page_products.router)          # /api/page/products/* — products without costs (page owner view)
app.include_router(job_tracking.router)          # /api/page/jobs/* and /api/admin/jobs/* — SSE job tracking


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


@app.on_event("startup")
async def _start_background_schedulers():
    asyncio.create_task(_intent_cache_cleanup_loop())
    asyncio.create_task(_cart_cleanup_loop())
    # Message-balance / catalog-lifecycle daily cron will be added when
    # page_accounts + purchases tables land — see blueprint section 7 pending (daily status cron).


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    detail = exc.detail
    if isinstance(detail, dict):
        message = detail.get("message", str(detail))
        errors = [
            ErrorDetail(field=k, message=str(v))
            for k, v in detail.items()
            if k != "message"
        ]
    else:
        message = str(detail)
        errors = []
    return JSONResponse(
        status_code=exc.status_code,
        content=ApiErrorResponse(success=False, message=message, errors=errors).model_dump(),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = []
    for err in exc.errors():
        loc = [str(x) for x in err.get("loc", []) if x != "body"]
        field = ".".join(loc) if loc else "request"
        msg = err.get("msg", "")
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, "):]
        errors.append(ErrorDetail(field=field, message=msg))
    return JSONResponse(
        status_code=422,
        content=ApiErrorResponse(
            success=False,
            message="Validation failed.",
            errors=errors,
        ).model_dump(),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content=ApiErrorResponse(
            success=False,
            message="An unexpected error occurred.",
            errors=[],
        ).model_dump(),
    )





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
    return ok(None, "Service is healthy.")


# ================= CACHE STATS (Admin) =================










# Page-info, business-info, analytics, and messaging endpoints moved to /page/*
# (see app/routers/page.py).


# ================= ORDER MANAGEMENT (Block C — page operator) =================
# The page operator (PageBearer JWT) lists and acts on the orders that end customers
# (via Messenger) placed through the checkout flow. Every endpoint scopes
# strictly to the logged-in page and 404s on anything owned by a different page
# (never leaks existence).
#
# End-customer notifications are sent with messenger.send_text_message() — the SAME
# non-raising sender the webhook flow uses, so a Send API failure (e.g. an
# expired token or, in tests, a synthetic PSID) logs [SEND ERROR] but never rolls
# back the status change the operator just made. The order/profile write is always
# committed BEFORE the send for exactly this reason.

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
    return ok(None, message)


# Product list/delete/patch endpoints moved to /page/products* (see routers/page.py).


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
    print(f"[WEBHOOK RECEIVED] raw_size={len(raw)} signature={request.headers.get('X-Hub-Signature-256', 'NONE')[:20]}...", flush=True)

    if not _valid_webhook_signature(raw, request.headers.get("X-Hub-Signature-256", "")):
        print(f"[WEBHOOK] Signature validation FAILED", flush=True)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid signature")

    print(f"[WEBHOOK] Signature validation PASSED", flush=True)

    # Acknowledge Meta immediately; do the (network-bound) reply work in the
    # background so a slow Graph API call can't trigger a Meta retry storm.
    try:
        data = json.loads(raw or b"{}")
        print(f"[WEBHOOK] Parsed JSON: object={data.get('object')}, entries={len(data.get('entry', []))}", flush=True)

        if data.get("object") == "page":
            for entry in data.get("entry", []):
                page_id = str(entry.get("id"))
                messages_in_entry = len(entry.get("messaging", []))
                print(f"[WEBHOOK] Page {page_id}: {messages_in_entry} messaging events", flush=True)

                for event in entry.get("messaging", []):
                    sender = (event.get("sender") or {}).get("id")
                    message = event.get("message") or {}
                    text = message.get("text")
                    is_echo = message.get("is_echo")

                    print(f"[WEBHOOK MESSAGE] page_id={page_id} sender={sender} text_len={len(text) if text else 0} is_echo={is_echo}", flush=True)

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
                        print(f"[WEBHOOK] Added to RECENT_MESSAGES (total: {len(RECENT_MESSAGES)})", flush=True)

                    background_tasks.add_task(process_messaging_event, event, page_id)
    except Exception as e:
        print(f"[WEBHOOK ERROR] {e}", flush=True)
        import traceback
        traceback.print_exc()

    return {"status": "ok"}


# ================= WEBHOOK TEST (Dev only) =================

@app.post("/webhook/test-message")
def webhook_test_message(page_id: str = Query(...), psid: str = Query(...), text: str = Query(...), background_tasks: BackgroundTasks = Depends()):
    """Development endpoint to simulate webhook messages without Meta integration.

    Usage: POST /webhook/test-message?page_id=12345&psid=67890&text=hello
    """
    if not os.getenv("DEV_MODE"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Dev endpoint not enabled")

    print(f"[WEBHOOK TEST] Simulating message: page_id={page_id} psid={psid} text={text}", flush=True)

    event = {
        "sender": {"id": psid},
        "message": {"text": text, "mid": f"test_{uuid.uuid4()}"}
    }

    record = {
        "page_id": page_id,
        "from_psid": psid,
        "text": text,
        "mid": event["message"]["mid"],
        "received_at": datetime.utcnow().isoformat() + "Z",
    }
    RECENT_MESSAGES.append(record)
    del RECENT_MESSAGES[:-MAX_RECENT]
    print(f"[WEBHOOK TEST] Added to RECENT_MESSAGES (total: {len(RECENT_MESSAGES)})", flush=True)

    background_tasks.add_task(process_messaging_event, event, page_id)

    return {"status": "ok", "message": "Test message queued"}


@app.get("/webhook/messages")
def get_recent_messages():
    """View recent messages received via webhook (last 200)."""
    return {"messages": RECENT_MESSAGES, "count": len(RECENT_MESSAGES)}
