"""What Meta itself says about a connected Page, read live for the admin's Page Details screen.

Every row is fetched from Meta when asked (never stored, never made up), says which Meta call it came from,
and when Meta refuses it carries Meta's own error text. The Page access token is never part of the answer.
`refresh_subscription` runs the real subscribe call (pages_manage_metadata) and reads everything back."""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.settings import settings
from app.integrations import meta_graph
from app.modules.pages.repositories import page_repo

_UNREACHABLE = "Could not reach Meta."


def _clean(text: str, token: str) -> str:
    """Meta's or the network's message, with the token removed in case a URL was quoted."""
    return str(text).replace(token, "***") if token else str(text)


def _row(key: str, label: str, source: str, value=None, *, ok: bool = True, error: str | None = None,
         kind: str = "text") -> dict:
    return {"key": key, "label": label, "source": source, "value": value, "ok": ok, "error": error, "kind": kind}


def _failed(key: str, label: str, source: str, error: str, token: str, kind: str = "text") -> dict:
    return _row(key, label, source, None, ok=False, error=_clean(error, token), kind=kind)


def _expiry(info: dict) -> str:
    if info.get("is_permanent"):
        return "Never expires"
    at = info.get("expires_at")
    return datetime.fromtimestamp(at, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if at else "Unknown"


def _connected_page(db: Session, page_id):
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    return page


def _dashboard_url() -> str | None:
    return f"https://developers.facebook.com/apps/{settings.META_APP_ID}/webhooks/" if settings.META_APP_ID else None


def check(db: Session, page_id) -> dict:
    page = _connected_page(db, page_id)
    base = {"page_id": str(page.id), "dashboard_url": _dashboard_url(),
            "checked_at": datetime.now(timezone.utc).isoformat(), "rows": []}
    if not (page.is_meta_connected and page.meta_page_id and page.meta_page_access_token):
        return {**base, "status": "not_connected", "message": "Meta is not connected yet."}
    pid, token = page.meta_page_id, page.meta_page_access_token
    rows = base["rows"]

    # The token first: it carries the Page's own id, which needs no permission beyond the token
    src = "GET /debug_token"
    info = None
    try:
        info = meta_graph.debug_token(token, settings.META_APP_ID, settings.META_APP_SECRET)
    except HTTPException as exc:
        token_error = str(exc.detail)

    # The Page itself. Meta may refuse to read the Page node without a permission we did not request; then the
    # id still comes from the token check and the name is the one saved when the Page was connected (labelled).
    src_page = "GET /{page-id}?fields=id,name,link"
    try:
        basic = meta_graph.get_page_basic(pid, token)
        rows += [_row("page_id", "Page ID", src_page, basic.get("id")),
                 _row("page_name", "Page name", src_page, basic.get("name"))]
        if basic.get("link"):
            rows.append(_row("page_link", "Page link", src_page, basic.get("link")))
    except meta_graph.MetaGraphError:
        profile_id = (info or {}).get("profile_id")
        rows.append(_row("page_id", "Page ID", "GET /debug_token (profile_id)", profile_id, ok=bool(profile_id),
                         error=None if profile_id else "Meta's token check did not return the Page id."))
        if page.page_name:
            rows.append(_row("page_name", "Page name", "Saved when the Page was connected (Meta: GET /me/accounts)",
                             page.page_name))
    try:
        pic = meta_graph.get_page_picture(pid) or {}
        rows.append(_row("page_photo", "Profile photo", "GET /{page-id}/picture", pic.get("url"), kind="image",
                         ok=bool(pic.get("url")), error=None if pic.get("url") else "Meta returned no picture."))
    except meta_graph.MetaGraphError as exc:
        rows.append(_failed("page_photo", "Profile photo", "GET /{page-id}/picture", str(exc), token, "image"))

    # The token and what it was granted
    if info is not None:
        app = " · ".join(str(x) for x in (info.get("application"), info.get("app_id")) if x) or "Unknown"
        rows += [_row("token_type", "Token type", src, info.get("type")),
                 _row("token_valid", "Token valid", src, "Yes" if info.get("is_valid") else "No", ok=bool(info.get("is_valid"))),
                 _row("token_expiry", "Token expiry", src, _expiry(info)),
                 _row("token_app", "Issued to app", src, app),
                 _row("token_permissions", "Permissions granted", src, list(info.get("scopes") or []), kind="list")]
    else:
        rows.append(_failed("token", "Token", src, token_error, token))

    # The webhook subscription (pages_manage_metadata)
    src = "GET /{page-id}/subscribed_apps"
    subs = meta_graph.get_subscribed_apps(pid, token)
    if subs.get("error"):
        rows.append(_failed("webhook", "Webhook subscription", src, subs["error"], token))
    else:
        names = [f"{a.get('name') or 'App'} · {a.get('id')}" for a in subs.get("apps") or []]
        rows += [_row("webhook_apps", "Subscribed apps", src, names or ["No app is subscribed"], ok=bool(names), kind="list"),
                 _row("webhook_events", "Events Meta sends us", src, subs.get("subscribed_fields") or [],
                      ok=bool(subs.get("subscribed_fields")), kind="list")]

    # Messenger settings (a Page without any returns empty, which is fine)
    src = "GET /{page-id}/messenger_profile"
    try:
        profile = meta_graph.get_messenger_profile(pid, token)
        greeting = [g.get("text") for g in profile.get("greeting") or [] if g.get("text")]
        rows += [_row("messenger_greeting", "Messenger greeting", src, greeting or "Not set"),
                 _row("messenger_get_started", "Get Started button", src,
                      "Set" if profile.get("get_started") else "Not set")]
    except meta_graph.MetaGraphError as exc:
        rows.append(_failed("messenger", "Messenger settings", src, str(exc), token))

    return {**base, "meta_page_id": pid, "status": "connected", "message": "Read from Meta just now."}


def refresh_subscription(db: Session, page_id) -> dict:
    """Run the real subscribe call, then read it all back. The subscribe answer is reported as Meta gave it."""
    page = _connected_page(db, page_id)
    if not (page.is_meta_connected and page.meta_page_id and page.meta_page_access_token):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Meta is not connected yet.")
    ok, note = meta_graph.subscribe_page_to_webhook(page.meta_page_id, page.meta_page_access_token)
    result = check(db, page_id)
    result["refresh"] = {"ok": bool(ok), "message": _clean(note, page.meta_page_access_token)}
    return result
