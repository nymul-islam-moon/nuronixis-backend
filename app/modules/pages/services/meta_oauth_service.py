"""Self-serve "Connect Facebook Page" (Facebook Login for Business).

A logged-in page owner starts the flow, logs in with Facebook, and the
callback binds exactly one Facebook Page to their own `pages` row. The
`pages` row id travels only through Redis (state), never through the browser.
Tokens never appear in URLs or logs.
"""
from __future__ import annotations

from urllib.parse import urlencode

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.core import secret_box
from app.core.settings import settings
from app.integrations import meta_graph, meta_oauth_store
from app.modules.pages.repositories import page_repo
from app.modules.pages.services import page_service
import logging

logger = logging.getLogger(__name__)

_ALLOWED_TASKS = {"MESSAGING", "MANAGE"}


def _frontend(path: str, **params) -> str:
    query = f"?{urlencode(params)}" if params else ""
    return f"{settings.FRONTEND_URL.rstrip('/')}{path}{query}"


def _dashboard(meta: str, reason: str | None = None) -> str:
    params = {"meta": meta}
    if reason:
        params["reason"] = reason
    return _frontend("/page/dashboard", **params)


def _bind_result_redirect(result: dict) -> str:
    if result["status"] != "connected":
        return _dashboard("error", result.get("reason") or "facebook_error")
    if result.get("warning"):
        return _dashboard("error", result["warning"])
    return _dashboard("connected")


def _user_businesses(user_token: str, page_id) -> list[dict]:
    """Best effort — a failure here must never block connecting the Page."""
    try:
        return meta_graph.list_user_businesses(user_token)
    except meta_graph.MetaGraphError as exc:
        logger.warning(f"[META OAUTH] page={page_id} businesses lookup failed: {exc} (code={exc.code})")
        return []


def start_url(page: models.Page) -> str:
    if not (settings.META_APP_ID and settings.META_LOGIN_CONFIG_ID and settings.META_OAUTH_REDIRECT_URI):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Facebook connection is not configured on the server.")
    state = meta_oauth_store.create_state(str(page.id))
    return meta_graph.oauth_dialog_url(state)


def handle_callback(db: Session, code: str | None, state: str | None, error: str | None) -> str:
    """Run the OAuth callback; always returns the frontend URL to redirect to."""
    saved = meta_oauth_store.consume_state(state)  # consumed even on cancel → single use
    if error:
        return _dashboard("cancelled")
    if not saved or not code:
        return _dashboard("error", "state_invalid")
    page = page_repo.get_by_id(db, saved["page_id"])
    if page is None:
        return _dashboard("error", "state_invalid")

    try:
        short_token = meta_graph.exchange_code_for_user_token(code)
        user_token = meta_graph.exchange_for_long_lived_user_token(short_token)
        fb_user_id = meta_graph.get_user_id(user_token)
        pages = meta_graph.list_user_pages(user_token)
    except meta_graph.MetaGraphError as exc:
        logger.warning(f"[META OAUTH] page={page.id} Graph error: {exc} (code={exc.code}/{exc.subcode})")
        return _dashboard("error", "facebook_error")
    businesses = _user_businesses(user_token, page.id)

    usable = [p for p in pages if _ALLOWED_TASKS & set(p.get("tasks") or []) and p.get("access_token")]
    if not usable:
        return _dashboard("error", "no_pages")
    if len(usable) == 1:
        p = usable[0]
        result = page_service.bind_meta_page_oauth(
            db, page, p["id"], p.get("name"), p.get("link"), p["access_token"], fb_user_id,
            businesses=businesses, picture=meta_graph.picture_data(p))
        return _bind_result_redirect(result)

    candidates = [{
        "id": str(p["id"]), "name": p.get("name"), "link": p.get("link"),
        "token_encrypted": secret_box.encrypt(p["access_token"]),
        "picture": meta_graph.picture_data(p),
    } for p in usable]
    sid = meta_oauth_store.save_selection(str(page.id), fb_user_id, candidates, businesses)
    return _frontend("/page/meta/select-page", sid=sid)


def _owned_selection(sid: str | None, page: models.Page) -> dict:
    sel = meta_oauth_store.get_selection(sid)
    if not sel or sel.get("page_id") != str(page.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="This page selection has expired. Start the connection again.")
    return sel


def list_selection(sid: str | None, page: models.Page) -> list[dict]:
    sel = _owned_selection(sid, page)
    return [{"id": p["id"], "name": p.get("name"), "link": p.get("link")} for p in sel["pages"]]


def select_page(db: Session, page: models.Page, sid: str, meta_page_id: str) -> dict:
    sel = _owned_selection(sid, page)
    choice = next((p for p in sel["pages"] if p["id"] == str(meta_page_id)), None)
    if choice is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That Page is not in this selection.")
    token = secret_box.decrypt(choice["token_encrypted"])
    result = page_service.bind_meta_page_oauth(
        db, page, choice["id"], choice.get("name"), choice.get("link"), token, sel["fb_user_id"],
        businesses=sel.get("businesses"), picture=choice.get("picture"))
    if result["status"] == "connected":
        meta_oauth_store.delete_selection(sid)
    return result
