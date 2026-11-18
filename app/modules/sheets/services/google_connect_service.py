"""Connect / disconnect a Google account and its order-records spreadsheet.

A shop owner connects from the Orders screen; the super admin from Console → System → Schedulers.
On connect the app creates the spreadsheet in that Google account ("<Page name>_order_records" or
"Nuronixis_customer_records"). Google sends the browser back to /api/google/oauth/callback, which
always ends in a redirect to the panel the owner started from; tokens never reach the browser.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from urllib.parse import urlencode

from sqlalchemy.orm import Session

from app import models
from app.core.http_errors import bad_request
from app.core.settings import settings
from app.integrations import google_sheets as gs
from app.modules.sheets.repositories import sheet_link_repo as repo
from app.modules.sheets.services import sheet_layout

logger = logging.getLogger(__name__)

SHOP_RETURN = "/shop/orders"
ADMIN_RETURN = "/console/system"


def _frontend(path: str, **params) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}{path}?{urlencode(params)}"


def _need_config() -> None:
    if not gs.configured():
        raise bad_request("Google Sheets is not set up on the server yet (GOOGLE_OAUTH_* settings).", 503)


# ── Reading ─────────────────────────────────────────────────────────────────────────

def link_for_page(db: Session, page_id: uuid.UUID):
    return repo.for_page(db, page_id)


def links_for_pages(db: Session, page_ids: list[uuid.UUID]) -> dict:
    return repo.for_pages(db, page_ids)


def admin_link(db: Session):
    return repo.admin(db)


def describe(link) -> dict:
    def iso(d):
        return d.isoformat() + "Z" if d else None
    if link is None or not link.spreadsheet_id:
        return {"configured": gs.configured(), "connected": False}
    return {"configured": gs.configured(), "connected": True, "email": link.google_email,
            "sheet_url": link.spreadsheet_url, "connected_at": iso(link.connected_at),
            "last_export_at": iso(link.last_export_at), "last_fetch_at": iso(link.last_fetch_at),
            "last_error": link.last_error}


def token_for(db: Session, link) -> str:
    """An access token for this link. A connection Google revoked is marked so the owner reconnects."""
    try:
        return gs.access_token(link.refresh_token)
    except gs.GoogleError as exc:
        record_error(db, link, str(exc))
        raise


def record_error(db: Session, link, message: str | None) -> None:
    link.last_error = (message or "")[:500] or None
    db.commit()


# ── Connecting ──────────────────────────────────────────────────────────────────────

def start_url_for_page(page: models.Page) -> str:
    _need_config()
    return gs.auth_url(gs.create_state({"page_id": str(page.id)}))


def start_url_for_admin() -> str:
    _need_config()
    return gs.auth_url(gs.create_state({"admin": True}))


def handle_callback(db: Session, code: str | None, state: str | None, error: str | None) -> str:
    owner = gs.consume_state(state)
    if owner is None:
        return _frontend(SHOP_RETURN, google="error", reason="expired")
    back = ADMIN_RETURN if owner.get("admin") else SHOP_RETURN
    extra = {"tab": "schedulers"} if owner.get("admin") else {}
    if error or not code:
        return _frontend(back, google="error", reason="cancelled", **extra)
    try:
        tokens = gs.exchange_code(code)
        if owner.get("admin"):
            _save(db, None, tokens, sheet_layout.ADMIN_TITLE, sheet_layout.admin_tabs())
        else:
            from app.modules.pages.services import page_service
            page = page_service.get_page(db, uuid.UUID(owner["page_id"]))
            if page is None:
                return _frontend(back, google="error", reason="page")
            _save(db, page.id, tokens, sheet_layout.page_title(page.page_name or page.page_username),
                  sheet_layout.page_tabs())
    except gs.GoogleError as exc:
        db.rollback()
        logger.warning("[GOOGLE] connect failed: %s", exc)
        return _frontend(back, google="error", reason="google", **extra)
    return _frontend(back, google="connected", **extra)


def _save(db: Session, page_id, tokens: dict, title: str, tabs: list) -> models.GoogleSheetLink:
    token = tokens["access_token"] or gs.access_token(tokens["refresh_token"])
    sheet = gs.create_spreadsheet(token, title, tabs)
    try:
        gs.batch_update(token, sheet["id"], [r for title, sid in sheet["tabs"].items()
                                             for r in sheet_layout.style_requests(title, sid)])
    except gs.GoogleError as exc:          # looks only; the next export styles it
        logger.warning("[GOOGLE] could not style the new sheet: %s", exc)
    old = repo.admin(db) if page_id is None else repo.for_page(db, page_id)
    if old is not None:
        if old.refresh_token != tokens["refresh_token"]:
            gs.revoke(old.refresh_token)
        repo.delete(db, old)
        db.flush()
    row = models.GoogleSheetLink(page_id=page_id, is_admin=page_id is None, google_email=tokens.get("email"),
                                 refresh_token=tokens["refresh_token"], spreadsheet_id=sheet["id"],
                                 spreadsheet_url=sheet["url"], connected_at=datetime.utcnow())
    repo.add(db, row)
    db.commit()
    return row


def disconnect(db: Session, link) -> None:
    """Forget the connection. The spreadsheet stays in the owner's Google Drive."""
    if link is None:
        return
    gs.revoke(link.refresh_token)
    repo.delete(db, link)
    db.commit()
