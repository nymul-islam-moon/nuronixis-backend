"""FastAPI app entry point. Wiring only — no business logic.

Every request handler lives in a module router under app/modules/.
See docs/cuebee_master_project_plan.md section 2.5 for the module rules.
"""
import logging
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi.errors import RateLimitExceeded
from dotenv import load_dotenv

from app.core.database import engine, Base, SessionLocal
from app.core import rate_limiting
from app.core import exception_handlers
from app.core.api_response import ok
from app.shared.system_log import SystemLogMiddleware

from app.modules.auth.routers import auth_routes
from app.modules.admin.routers import admin
from app.modules.pages.routers import page, page_business_profile
from app.modules.billing.routers import (
    admin_server_tier, admin_product_pack, admin_message_pack, admin_page_account,
    admin_top_up_request, page_top_up_request, page_catalog, page_purchases,
    admin_bundle_pack,
)
from app.modules.catalog.routers import (
    admin_failed_products, admin_adaptive, page_product_upload,
    admin_product_upload, admin_product_costs, page_products, job_tracking,
)
from app.modules.customers.routers import admin_inventory
from app.modules.bot.routers import webhook as bot_webhook
from app.modules.bot.services import schedulers
from app.modules.billing.services import schedulers as billing_schedulers


load_dotenv()

# ── Startup: extensions → tables → seeds ──────────────────────────────────
# Extensions must exist BEFORE create_all() because some columns declare
# vector(...) types that depend on pgvector. Index creation and every seed
# (admin, fixture data) is handled by app.bootstrap after tables exist.
# See app/bootstrap/__init__.py for the full contract.
from app import bootstrap
bootstrap.enable_extensions(engine)

# Schema management: no migration tool. Base.metadata.create_all() creates
# any MISSING tables on startup — it will NOT alter existing ones. See
# CLAUDE.md for the drop-and-recreate procedure when a column needs to
# change. (For a full wipe use: docker compose down -v && docker compose up -d.)
Base.metadata.create_all(bind=engine)

bootstrap.run_startup(engine, SessionLocal)

# Seed static intent phrases once per process boot.
schedulers.seed_static_phrases()


# ── App + middleware ──────────────────────────────────────────────────────

app = FastAPI(title="CueBeeTest API")

_cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:3001").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(SystemLogMiddleware)

app.state.limiter = rate_limiting.limiter
app.add_exception_handler(RateLimitExceeded, rate_limiting.custom_rate_limit_exceeded_handler)

exception_handlers.register(app)


# ── Background schedulers ─────────────────────────────────────────────────

@app.on_event("startup")
async def _start_background_schedulers():
    schedulers.start_all()
    billing_schedulers.start_all()


@app.on_event("shutdown")
async def _close_integrations():
    # S7.M1 — release the ARQ enqueue pool if it was opened during this
    # process's lifetime. Safe no-op if never used.
    from app.integrations.arq_queue import close_arq_pool
    await close_arq_pool()


# ── Routers ───────────────────────────────────────────────────────────────

app.include_router(auth_routes.router)          # /api/auth/*
app.include_router(admin.router)                # /api/admin/*
app.include_router(admin_server_tier.router)    # /api/admin/server-access-tiers/*
app.include_router(admin_product_pack.router)   # /api/admin/product-packs/*
app.include_router(admin_message_pack.router)   # /api/admin/message-packs/*
app.include_router(admin_bundle_pack.router)    # /api/admin/bundle-packs/* (S6.M6, unified SKU)
app.include_router(admin_page_account.router)   # /api/admin/pages/{id}/account, /purchases, /costs
app.include_router(admin_top_up_request.router) # /api/admin/topup-requests/*
app.include_router(page_top_up_request.router)  # /api/page/topup-requests/*
app.include_router(page_catalog.router)         # /api/page/catalog/*
app.include_router(page_purchases.router)       # /api/page/purchases/*, /invoice.pdf
app.include_router(admin_failed_products.router)  # /api/admin/pages/{id}/failed-products
app.include_router(admin_adaptive.router)       # /api/admin/adaptive/*
app.include_router(page.router)                 # /api/page/*
app.include_router(page_business_profile.router)  # /api/page/business-info/*
app.include_router(page_product_upload.router)  # /api/page/uploads/*
app.include_router(admin_product_upload.router) # /api/admin/product-uploads/*
app.include_router(admin_product_costs.router)  # /api/admin/pages/{id}/products/*
app.include_router(page_products.router)        # /api/page/products/*
app.include_router(job_tracking.router)         # /api/page/jobs/*, /api/admin/jobs/*
app.include_router(admin_inventory.router)      # /api/inventory/adjust/*
app.include_router(bot_webhook.router)          # /webhook, /webhook/test-message, /webhook/messages, /admin/webhook/events


# ── Health + frontend log relay ───────────────────────────────────────────
# Kept inline because they have no business logic and no module ownership.

@app.get("/health")
def health_check():
    return ok(None, "Service is healthy.")


_frontend_logger = logging.getLogger("frontend")


@app.post("/api/log/frontend")
async def log_frontend(request):
    """Relay frontend log entries to Python logging so they appear in docker logs."""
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
