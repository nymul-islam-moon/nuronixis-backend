"""Google Sheet connection and order fetch.

- GET    /api/google/oauth/callback         Google's redirect target (public; always a 302 back to the panel)
- GET    /api/page/google                   the shop's connection, export time and fetch limit
- GET    /api/page/google/connect           URL of Google's consent screen
- DELETE /api/page/google                   disconnect (the spreadsheet stays in the owner's Drive)
- POST   /api/page/orders/sync-sheet        Sync: confirmed orders go to the sheet, unconfirmed
                                            orders and preorders come back (limited per day)
- POST   /api/page/google/clear-confirmed   empty the Confirmed tab (any time)
- GET/DELETE /api/admin/google, GET /api/admin/google/connect   the super admin's Customers sheet
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.modules.ops.services import scheduler_service
from app.modules.customers.services import order_sheet_fetch
from app.modules.sheets.services import google_connect_service as svc

public = APIRouter(prefix="/api/google", tags=["google"])
page_router = APIRouter(prefix="/api/page", tags=["page:google"])
admin_router = APIRouter(prefix="/api/admin/google", tags=["admin:google"])


@public.get("/oauth/callback", include_in_schema=False)
def oauth_callback(code: str | None = Query(None), state: str | None = Query(None),
                   error: str | None = Query(None), db: Session = Depends(get_db)):
    return RedirectResponse(svc.handle_callback(db, code, state, error), status_code=status.HTTP_302_FOUND)


# ── Shop owner ──────────────────────────────────────────────────────────────────────

@page_router.get("/google")
def page_google(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    key = scheduler_service.ORDER_EXPORT
    opts = scheduler_service.options(db, key)
    job = scheduler_service.describe(db, key)
    link = svc.link_for_page(db, page.id)
    return ok({**svc.describe(link), "export_time": job["daily_time"], "next_export_at": job["next_run_at"],
               "keep_unconnected_days": opts["keep_unconnected_days"],
               "fetched_hold_hours": opts["fetched_hold_hours"],
               "syncs_per_day": opts["syncs_per_day"], "syncs_used_today": order_sheet_fetch.syncs_today(page)},
              "Google Sheet status retrieved.")


@page_router.get("/google/connect")
def page_google_connect(page: models.Page = Depends(auth.get_current_page)):
    return ok({"url": svc.start_url_for_page(page)}, "Google sign-in URL created.")


@page_router.delete("/google")
def page_google_disconnect(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    svc.disconnect(db, svc.link_for_page(db, page.id))
    return ok({"connected": False}, "Google Sheet disconnected. The spreadsheet stays in your Google Drive.")


@page_router.post("/orders/sync-sheet")
def sync_sheet(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    result = order_sheet_fetch.sync(db, page, scheduler_service.options(db, scheduler_service.ORDER_EXPORT))
    n = result["orders"]
    sent = result["orders_sent"]
    msg = (f"{sent} confirmed order{'s' if sent != 1 else ''} saved to your Google Sheet and removed from the system. " if sent else "")
    msg += (f"{n} order{'s' if n != 1 else ''} fetched from your Google Sheet." if n
            else "No unconfirmed orders or preorders in your Google Sheet.")
    if result["removed_products"]:
        msg += (" These products no longer exist: " + ", ".join(result["removed_products"])
                + ". Orders with them can only be cancelled.")
    if result["skipped_rows"]:
        msg += f" {result['skipped_rows']} incomplete row{'s were' if result['skipped_rows'] != 1 else ' was'} skipped."
    left = result["syncs_left"]
    msg += f" {left} sync{'s' if left != 1 else ''} left today."
    return ok(result, msg)


@page_router.post("/google/clear-confirmed")
def clear_confirmed(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    n = order_sheet_fetch.clear_confirmed(db, page)
    return ok({"removed": n}, f"{n} confirmed order row{'s' if n != 1 else ''} removed from your Google Sheet."
              if n else "The Confirmed tab is already empty.")


# ── Super admin (Customers sheet) ─────────────────────────────────────────────────────

@admin_router.get("")
def admin_google(admin: models.Admin = Depends(auth.get_current_admin), db: Session = Depends(get_db)):
    return ok(svc.describe(svc.admin_link(db)), "Customers sheet status retrieved.")


@admin_router.get("/connect")
def admin_google_connect(admin: models.Admin = Depends(auth.get_current_admin)):
    return ok({"url": svc.start_url_for_admin()}, "Google sign-in URL created.")


@admin_router.delete("")
def admin_google_disconnect(admin: models.Admin = Depends(auth.get_current_admin), db: Session = Depends(get_db)):
    svc.disconnect(db, svc.admin_link(db))
    return ok({"connected": False}, "Customers sheet disconnected. The spreadsheet stays in your Google Drive.")
