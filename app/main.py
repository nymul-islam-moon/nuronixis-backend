from fastapi import FastAPI, Depends, HTTPException, status, Request, Query, BackgroundTasks
import logging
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
from app.core.database import engine, get_db, Base, SessionLocal
from app import models, schemas
from app.core import auth, cache, rate_limiting
from app.modules.catalog.services import ingest
from app.modules.bot.services import intent
from app.modules.customers.services import inventory
from app.core.api_response import ApiErrorResponse, ErrorDetail, ok
from app.modules.bot.services.messenger import process_messaging_event
from app.integrations.meta_graph import _meta_error_message
from app.modules.billing.routers import admin_server_tier, admin_product_pack, admin_message_pack, admin_page_account
from app.modules.catalog.routers import admin_failed_products, admin_adaptive, page_product_upload, admin_product_upload, admin_product_costs, page_products, job_tracking
from app.modules.auth.routers import auth_routes
from app.modules.admin.routers import admin
from app.modules.pages.routers import page, page_business_profile
from app.shared.system_log import SystemLogMiddleware, system_log  # SYSTEM_LOG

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


# ================= FRONTEND LOG RELAY =================

_frontend_logger = logging.getLogger("frontend")


@app.post("/api/log/frontend")
async def log_frontend(request: Request):
    """Relay frontend log entries to Python's logging module so they appear in docker logs.

    Accepts JSON body: {"level": "info|warn|error", "message": "...", "context": {...}}
    No auth required — this is a logging sink only.
    """
    try:
        body = await request.json()
    except Exception:
        body = {}

    level = str(body.get("level", "info")).lower()
    message = str(body.get("message", ""))
    context = body.get("context", {})

    log_line = f"[FRONTEND] {message} {context}" if context else f"[FRONTEND] {message}"

    if level == "error":
        _frontend_logger.error(log_line)
    elif level in ("warn", "warning"):
        _frontend_logger.warning(log_line)
    else:
        _frontend_logger.info(log_line)

    return {"ok": True}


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
async def webhook_receive(request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    from app.core.logger import webhook_logger, error_logger
    from app.modules.bot.services.webhook_service import process_webhook_payload, WebhookProcessingError

    raw = await request.body()
    signature_header = request.headers.get("X-Hub-Signature-256", "")
    signature_valid = _valid_webhook_signature(raw, signature_header)

    webhook_logger.info(
        f"Webhook received: size={len(raw)} bytes, signature_valid={signature_valid}"
    )

    try:
        # Process webhook payload
        results = process_webhook_payload(db, raw, signature_valid)

        webhook_logger.info(
            f"Webhook processing complete: "
            f"total={results['total_events']} "
            f"processed={results['processed_events']} "
            f"failed={results['failed_events']}"
        )

        # Queue message processing in background
        try:
            data = json.loads(raw or b"{}")
            if data.get("object") == "page":
                for entry in data.get("entry", []):
                    page_id = str(entry.get("id"))
                    for event in entry.get("messaging", []):
                        sender = (event.get("sender") or {}).get("id")
                        message = event.get("message") or {}
                        text = message.get("text")

                        # Only process valid messages (not echoes)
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

                            # Queue async message processing
                            background_tasks.add_task(process_messaging_event, event, page_id)
                            webhook_logger.debug(
                                f"Queued message processing: page={page_id} sender={sender}"
                            )
        except Exception as e:
            error_logger.error(f"Error queueing message processing: {str(e)}", exc_info=True)

        return {"status": "ok", "processed": results["processed_events"]}

    except WebhookProcessingError as e:
        webhook_logger.warning(f"Webhook processing error: {e.message} ({e.error_code})")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=e.message
        )
    except Exception as e:
        error_logger.error(f"Unexpected webhook error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Webhook processing failed"
        )


# ================= WEBHOOK TEST & DEBUG (Dev only) =================

@app.post("/webhook/test-message")
def webhook_test_message(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    page_id: str = Query(...),
    psid: str = Query(...),
    text: str = Query(...),
):
    """Development endpoint to simulate webhook messages without Meta integration.

    Usage: POST /webhook/test-message?page_id=12345&psid=67890&text=hello
    """
    from app.core.logger import webhook_logger

    if not os.getenv("DEV_MODE"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Dev endpoint not enabled")

    webhook_logger.info(f"Test message: page_id={page_id} psid={psid} text={text[:50]}")

    try:
        # Verify page exists
        page = db.query(models.Page).filter(models.Page.meta_page_id == page_id).first()
        if not page:
            webhook_logger.warning(f"Page {page_id} not found")
            raise HTTPException(status_code=404, detail=f"Page {page_id} not found")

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

        background_tasks.add_task(process_messaging_event, event, page_id)
        webhook_logger.info(f"Test message queued successfully")

        return ok({"message_id": event["message"]["mid"]}, "Test message queued")

    except HTTPException:
        raise
    except Exception as e:
        from app.core.logger import error_logger
        error_logger.error(f"Test message error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to queue test message")


@app.get("/webhook/messages")
def get_recent_messages(limit: int = Query(200)):
    """View recent messages received via webhook."""
    from app.core.logger import webhook_logger
    webhook_logger.debug(f"Fetching recent messages (limit={limit})")
    return ok(
        {
            "messages": RECENT_MESSAGES[-limit:],
            "count": len(RECENT_MESSAGES),
        },
        "Recent messages retrieved"
    )


@app.get("/admin/webhook/events")
def get_webhook_events(
    page_id: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None),
    limit: int = Query(50),
    offset: int = Query(0),
    db: Session = Depends(get_db),
):
    """Admin endpoint to view webhook event history."""
    from app.core.logger import webhook_logger

    webhook_logger.info(f"Fetching webhook events: page_id={page_id} status={status_filter}")

    try:
        query = db.query(models.WebhookEvent)

        if page_id:
            query = query.filter(models.WebhookEvent.page_id == page_id)
        if status_filter:
            query = query.filter(models.WebhookEvent.status == status_filter)

        total = query.count()
        events = query.order_by(models.WebhookEvent.created_at.desc()).offset(offset).limit(limit).all()

        return ok(
            {
                "events": [
                    {
                        "id": str(e.id),
                        "page_id": e.page_id,
                        "event_type": e.event_type,
                        "sender_psid": e.sender_psid,
                        "message_text": e.message_text,
                        "status": e.status,
                        "signature_valid": e.signature_valid,
                        "error_message": e.error_message,
                        "created_at": e.created_at.isoformat() if e.created_at else None,
                        "processed_at": e.processed_at.isoformat() if e.processed_at else None,
                    }
                    for e in events
                ],
                "pagination": {
                    "total": total,
                    "offset": offset,
                    "limit": limit,
                    "has_next": (offset + limit) < total,
                },
            },
            "Webhook events retrieved"
        )
    except Exception as e:
        from app.core.logger import error_logger
        error_logger.error(f"Error fetching webhook events: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch webhook events")
