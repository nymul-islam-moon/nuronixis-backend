"""FastAPI app entry point. Wiring only — no business logic.

Every request handler lives in a module router under app/modules/.
See docs/runbooks/arch-lint.md for the module-boundary rules.
"""
import os

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from slowapi.errors import RateLimitExceeded
from dotenv import load_dotenv

from app.core.database import engine, Base, SessionLocal
from app.core import rate_limiting
from app.core import exception_handlers
from app.core import log_portal
from app.core.request_context import RequestContextMiddleware
from app.core.api_response import ok
from app.core.settings import settings

from app.modules.auth.routers import auth_routes, docs_routes
from app.modules.admin.routers import admin
from app.modules.pages.routers import page, page_business_profile, page_inbox, page_live_products, page_orders, page_notifications
from app.modules.billing.routers import (
    admin_page_account, page_purchases, admin_bundle_pack, page_subscription,
    admin_server_config, public_pricing,
)
from app.modules.catalog.routers import (
    admin_failed_products, admin_adaptive, page_product_upload, admin_attributes, page_attributes,
    admin_product_upload, admin_product_costs, page_products, job_tracking,
)
from app.modules.customers.routers import admin_inventory, admin_customers, page_flags, page_handoffs
from app.modules.bot.routers import webhook as bot_webhook
from app.modules.pages.routers import meta_public
from app.modules.admin.routers import admin_ai_api, admin_deletion_requests, admin_managers, admin_notifications, manager_notifications, manager_panel
from app.modules.site.routers import site as site_routes
from app.modules.ops.routers import ops as ops_routes, admin_ops, admin_schedulers, tester as tester_routes, tester_lab as tester_lab_routes
from app.modules.sheets.routers import google_routes
from app.modules.bot.services import schedulers


load_dotenv()

# N50 — this process's logs also go to the Log Portal (logs/system/backend/).
log_portal.setup("backend")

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


# ── App + middleware ──────────────────────────────────────────────────────

# Default docs disabled — served by docs_routes behind the admin login (N47).
app = FastAPI(title="Nuronixis API", docs_url=None, redoc_url=None, openapi_url=None)

_cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:3001").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Outermost of our middlewares: request id + access line for every request.
app.add_middleware(RequestContextMiddleware)

app.state.limiter = rate_limiting.limiter
app.add_exception_handler(RateLimitExceeded, rate_limiting.custom_rate_limit_exceeded_handler)

exception_handlers.register(app)


# ── Background schedulers ─────────────────────────────────────────────────

@app.on_event("startup")
async def _start_background_schedulers():
    schedulers.start_all()


@app.on_event("shutdown")
async def _close_integrations():
    # S7.M1 — release the ARQ enqueue pool if it was opened during this
    # process's lifetime. Safe no-op if never used.
    from app.integrations.arq_queue import close_arq_pool
    await close_arq_pool()


# ── Routers ───────────────────────────────────────────────────────────────

app.include_router(auth_routes.router)          # /api/auth/*
app.include_router(docs_routes.router)            # /docs, /redoc, /openapi.json (admin login)
app.include_router(admin.router)                # /api/admin/*
app.include_router(admin_bundle_pack.router)    # /api/admin/bundle-packs/*
app.include_router(public_pricing.router)       # /api/public/bundle-packs — unauthenticated, homepage pricing
app.include_router(admin_page_account.router)   # /api/admin/pages/{id}/account, /purchases, /costs/summary
app.include_router(page_purchases.router)       # /api/page/purchases/*, /invoice.pdf
app.include_router(page_subscription.router)    # /api/page/subscription, /bundle-packs
app.include_router(admin_server_config.router)  # /api/admin/server-config
app.include_router(admin_failed_products.router)  # /api/admin/pages/{id}/failed-products
app.include_router(admin_adaptive.router)       # /api/admin/adaptive/*
app.include_router(page.router)
app.include_router(page_notifications.router)          # /api/page/notifications
app.include_router(page_orders.router)             # /api/page/orders/*
app.include_router(page_inbox.router)              # /api/page/inbox/*
app.include_router(page_live_products.router)      # /api/page/products, /search, /inventory, /cache
app.include_router(page_business_profile.router)  # /api/page/business-info/*
app.include_router(page_product_upload.router)  # /api/page/uploads/*
app.include_router(admin_attributes.router)    # /api/admin/attributes
app.include_router(page_attributes.router)     # /api/page/attributes
app.include_router(admin_product_upload.router) # /api/admin/product-uploads/*
app.include_router(admin_product_costs.router)  # /api/admin/pages/{id}/products/*
app.include_router(page_products.router)        # /api/page/products/*
app.include_router(job_tracking.router)         # /api/page/jobs/*, /api/admin/jobs/*
app.include_router(admin_inventory.router)      # /api/inventory/adjust/*
app.include_router(admin_customers.router)      # /api/admin/pages/{id}/customers/{psid}/data (erase)
from app.modules.pages.routers import page_bot
app.include_router(page_bot.router)             # /api/page/bot — owner pauses the bot
app.include_router(page_handoffs.router)        # /api/page/handoffs — customers waiting for an expert
app.include_router(page_flags.router)           # /api/page/flags/* — owner's fake-order flags
app.include_router(bot_webhook.router)          # /webhook, /webhook/test-message, /webhook/messages, /admin/webhook/events
app.include_router(admin_ai_api.router)                 # /api/admin/ai-api
app.include_router(admin_notifications.router)          # /api/admin/notifications
app.include_router(manager_notifications.router)        # /api/manager/notifications
app.include_router(admin_managers.router)             # /api/admin/managers, /api/admin/manager-requests
app.include_router(manager_panel.router)             # /api/manager/* (manager accounts only)
app.include_router(admin_deletion_requests.router)  # /api/admin/deletion-requests
app.include_router(meta_public.router)          # /api/meta/oauth/callback, /deauthorize, /data-deletion (public)
app.include_router(google_routes.public)        # /api/google/oauth/callback (public)
app.include_router(google_routes.page_router)   # /api/page/google, /api/page/orders/fetch-from-sheet
app.include_router(google_routes.admin_router)  # /api/admin/google (Customers sheet)
app.include_router(admin_schedulers.router)     # /api/admin/schedulers
app.include_router(site_routes.router)          # /api/site/branding (public company details)
app.include_router(ops_routes.router)           # /api/ops/* — System Monitor (admin JWT or read-only token)
app.include_router(admin_ops.router)            # /api/admin/ops/* — tokens, log budget, cleanup
app.include_router(tester_lab_routes.router)     # /api/ops/tester/load, /runs — Test Lab
app.include_router(tester_routes.router)         # /api/ops/tester/* — Bot Tester (admin JWT or tester token)

# Public website assets (logo) uploaded from Admin → Settings → Branding.
# Only media/site/ is exposed; product uploads elsewhere in media/ stay private.
_SITE_MEDIA = os.path.join(settings.MEDIA_ROOT, "site")
os.makedirs(_SITE_MEDIA, exist_ok=True)
app.mount("/media/site", StaticFiles(directory=_SITE_MEDIA), name="site-media")
# N61 — page profile photos (small square JPEGs copied from Meta on connect).
_PAGE_PHOTOS = os.path.join(settings.MEDIA_ROOT, "page-photos")
os.makedirs(_PAGE_PHOTOS, exist_ok=True)
app.mount("/media/page-photos", StaticFiles(directory=_PAGE_PHOTOS), name="page-photos")


# ── Health + frontend log relay ───────────────────────────────────────────
# Kept inline because they have no business logic and no module ownership.

@app.get("/health")
def health_check():
    return ok({}, "Service is healthy.")


# The relay is unauthenticated (the login screen logs too), so cap both the
# request rate and the size of what one request can write.
_FRONTEND_LOG_RATE_LIMIT = os.getenv("FRONTEND_LOG_RATE_LIMIT", "120/minute")
_FRONTEND_LOG_MAX_CHARS = 2000


def _clip(value) -> str:
    text = str(value)
    if len(text) > _FRONTEND_LOG_MAX_CHARS:
        return text[:_FRONTEND_LOG_MAX_CHARS] + f"... [truncated {len(text) - _FRONTEND_LOG_MAX_CHARS} chars]"
    return text


@app.post("/api/log/frontend")
@rate_limiting.limiter.limit(_FRONTEND_LOG_RATE_LIMIT)
async def log_frontend(request: Request):
    """Browser warnings/errors → Log Portal (logs/system/frontend/); errors
    also go to the grouped error tracker (N50)."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}

    level = str(body.get("level", "info")).lower()
    level = {"warn": "warning"}.get(level, level)
    if level not in ("info", "warning", "error"):
        level = "info"
    message = _clip(body.get("message", ""))
    context = body.get("context") if isinstance(body.get("context"), dict) else {}

    log_portal.write_system("frontend", {
        "level": level,
        "msg": message,
        "context": _clip(context) if context else None,
        "page": _clip(request.headers.get("referer", ""))[:300],
    })
    if level == "error":
        detail = context.get("message") or context.get("status") or ""
        log_portal.report_error({
            "source": "frontend",
            "error_type": "FrontendError",
            "message": log_portal.redact(f"{message} {detail}".strip())[:1000],
            "location": None,
            "traceback": log_portal.redact(_clip(context.get("stack") or "")) or None,
            "request_id": None,
        })

    return {"ok": True}
