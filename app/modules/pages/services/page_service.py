import logging
import uuid
from datetime import datetime
from typing import Optional
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models, schemas
from app.core import auth, list_cache
from app.core.settings import settings
from app.integrations.meta_graph import subscribe_page_to_webhook, unsubscribe_page_from_webhook, get_page_picture
from app.modules.pages.repositories import page_repo, page_operator_repo, business_profile_repo
from app.modules.pages.services import profile_picture_service
from app.modules.admin.services import notification_service

logger = logging.getLogger(__name__)


# ── Cross-module read helpers (module-boundary rule 2) ─────────────────────
# Other modules import from here instead of reaching into
# modules.pages.repositories.* directly. Keep these thin — just pass through.

def get_page(db: Session, page_id: uuid.UUID) -> Optional[models.Page]:
    return page_repo.get_by_id(db, page_id)


def set_tester_orders_allowed(db: Session, page_id: uuid.UUID, allowed: bool) -> Optional[models.Page]:
    """Admin switch: may Bot Tester customers create orders on this Page?"""
    page = page_repo.get_by_id(db, page_id)
    if page is None:
        return None
    return page_repo.update_meta(db, page, {"tester_orders_allowed": bool(allowed)})


def names_by_id(db: Session) -> dict:
    return page_repo.names_by_id(db)


def get_page_or_404(db: Session, page_id: uuid.UUID) -> models.Page:
    p = page_repo.get_by_id(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    return p


def list_pages(db: Session) -> list[models.Page]:
    return page_repo.list_all(db)


def list_pages_page(db: Session, params, *, manager_id=None, meta=None):
    return page_repo.list_page(db, params, manager_id=manager_id, meta=meta)


def page_stats(db: Session) -> dict:
    return page_repo.stats(db)


def page_options(db: Session, params, *, manager_id=None):
    return page_repo.options(db, params, manager_id=manager_id)


def get_page_by_username(db: Session, page_username: str) -> Optional[models.Page]:
    """Auth uses this for page-owner login."""
    return page_operator_repo.get_page_by_username(db, page_username)


def get_page_by_meta_id(db: Session, meta_page_id: str) -> Optional[models.Page]:
    """Bot webhook uses this to resolve incoming events to a page.

    During a Bot Tester dry run the page may have no Meta id at all; the runner
    passes "tester:<page uuid>" and it resolves here, for that run only."""
    from app.modules.bot.services import tester_context  # noqa: PLC0415
    run = tester_context.current()
    if run is not None and meta_page_id == tester_context.page_key(run.page_id):
        return page_repo.get_by_id(db, run.page_id)
    return page_repo.get_by_meta_page_id(db, meta_page_id)


# ── S6a: cached page reference for the bot's hot path ─────────────────────
# Every reply used to look the page up by Meta id several times (task
# wrapper, outbound log, quota decrement — the last two once per chunk).
# Those callers only need a few stable fields, so they read a small
# per-process snapshot cached for _PAGE_REF_TTL seconds. Toggling the
# conversation log reaches other processes within that window.

_PAGE_REF_TTL = 60.0
_PAGE_REF_MISS_TTL = 10.0
_page_refs: dict[str, tuple[float, Optional["PageRef"]]] = {}


class PageRef:
    """Read-only subset of a Page row; safe to share across sessions."""
    __slots__ = ("id", "meta_page_id", "page_username", "page_name")

    def __init__(self, page: models.Page):
        self.id = page.id
        self.meta_page_id = page.meta_page_id
        self.page_username = page.page_username
        self.page_name = page.page_name


def get_page_ref_by_meta_id(meta_page_id: str) -> Optional[PageRef]:
    """Cached PageRef by Meta page id (opens its own session on a miss)."""
    import time
    from app.core.database import SessionLocal
    key = str(meta_page_id)
    hit = _page_refs.get(key)
    now = time.monotonic()
    if hit is not None and hit[0] > now:
        return hit[1]
    db = SessionLocal()
    try:
        page = page_repo.get_by_meta_page_id(db, key)
        ref = PageRef(page) if page is not None else None
    finally:
        db.close()
    _page_refs[key] = (now + (_PAGE_REF_TTL if ref else _PAGE_REF_MISS_TTL), ref)
    return ref


def invalidate_page_ref(meta_page_id: Optional[str]) -> None:
    if meta_page_id:
        _page_refs.pop(str(meta_page_id), None)


def get_business_profile(db: Session, page_id: uuid.UUID) -> Optional[models.BusinessProfile]:
    """S8.M11 cross-module: admin order-review reads max_delivery_days."""
    return page_operator_repo.get_business_profile(db, page_id)


# ── Admin-triggered password reset (S2.M2 pivoted) ────────────────────────

def admin_reset_page_password(db: Session, page_id: uuid.UUID) -> dict:
    """S2.M2 (pivoted) — admin panel triggers this to mint a fresh password
    for a page. Bumps the page's session_epoch so any currently-authenticated
    browser tab dies on its next request.

    Returns {new_password} plaintext ONCE — admin is responsible for
    delivering it to the page owner. The plaintext is not stored anywhere;
    only its hash lives in the DB.
    """
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    new_password = auth.generate_password()
    new_hash = auth.hash_password(new_password)
    page_repo.reset_password_and_bump_epoch(db, page, new_hash)
    return {
        "page_id": str(page.id),
        "page_username": page.page_username,
        "new_password": new_password,
        "session_epoch": page.session_epoch,
        "message": "Password reset. Every existing session for this page has been invalidated.",
    }


# ── Bulk admin actions (S3.M1) ────────────────────────────────────────────

def list_manager_pages(db: Session, manager_id: uuid.UUID) -> list[models.Page]:
    return page_repo.list_for_manager(db, manager_id)


def get_manager_page_or_404(db: Session, page_id: uuid.UUID, manager_id: uuid.UUID) -> models.Page:
    """A manager's own Page, or 404 (never 403: another manager's Page must look like it does not exist)."""
    page = page_repo.get_for_manager(db, page_id, manager_id)
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    return page


def set_manager(db: Session, page_id: uuid.UUID, manager_id: Optional[uuid.UUID]) -> models.Page:
    page = get_page_or_404(db, page_id)
    return page_repo.update_meta(db, page, {"manager_id": manager_id})


def pages_per_manager(db: Session, manager_ids=None) -> dict:
    return page_repo.count_by_manager(db, manager_ids)


def register_page(db: Session, data: schemas.PageCreate,
                  admin: models.Admin, manager_id: Optional[uuid.UUID] = None) -> dict:
    """Register a page without Meta or business profile. Meta is connected by the page owner via Facebook Login (meta_oauth_service).
    Business profile is set by page owner after login. Page starts with empty BusinessProfile."""
    if page_repo.get_by_username(db, data.page_username):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Page username already exists",
        )

    generated = None if data.page_password else auth.generate_password()
    page = models.Page(
        page_username=data.page_username,
        page_password_hash=auth.hash_password(data.page_password or generated),
        is_meta_connected=False,
        manager_id=manager_id,
    )
    page = page_repo.create(db, page)

    # Create empty BusinessProfile — page owner fills it in after login
    from app.modules.pages.services.address_fields import DEFAULT_ADDRESS_FIELD_CONFIG
    business_profile = models.BusinessProfile(
        page_id=page.id,
        address_field_config=list(DEFAULT_ADDRESS_FIELD_CONFIG),
    )
    db.add(business_profile)
    db.commit()
    db.refresh(business_profile)

    list_cache.bump("admin")           # Page counts and the Page picker change
    return {
        "status": "success",
        "message": f"Page '{data.page_username}' registered. Page owner will complete business profile after login.",
        "page_id": page.id,
        "page_username": page.page_username,
        "is_meta_connected": False,
        "generated_password": generated,     # shown once; None when the caller typed a password
    }


# ── Meta connection notices (super admin + the Page's manager) ─────────────────────────────────────

def _meta_key(page: models.Page) -> str:
    return f"meta:{page.id}"


def _notify_meta_problem(db: Session, page: models.Page, *, kind: str, severity: str, label: str, body: str,
                         reason: str | None = None) -> None:
    name = page.page_name or page.page_username
    notification_service.to_page_watchers(
        db, page, kind=kind, category="meta", severity=severity, label=label, title=f"{name} · {label}",
        body=body, dedupe_key=_meta_key(page),
        details={"Reason": reason, "Meta Page ID": page.meta_page_id})


def _notify_meta_connected(db: Session, page: models.Page) -> None:
    name = page.page_name or page.page_username
    notification_service.resolve_page_watchers(db, page, _meta_key(page), "Reconnected")
    notification_service.to_page_watchers(
        db, page, kind="meta_connected", category="meta", severity="info", label="Meta connected",
        title=f"{name} · Meta connected", body="The Page is connected and the bot can answer its customers.",
        dedupe_key=f"meta-connected:{page.id}", details={"Meta Page ID": page.meta_page_id})


def disconnect_meta(db: Session, page_id: uuid.UUID, admin: models.Admin) -> dict:
    """Admin route wrapper around disconnect_meta_for_page."""
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    return disconnect_meta_for_page(db, page)


def disconnect_meta_for_page(db: Session, page: models.Page, notify: bool = True) -> dict:
    """Revoke the page's Meta connection: best-effort unsubscribe from the
    webhook at Meta, then forget every stored credential. meta_page_id is
    cleared too, so any message Meta still delivers is dropped as an
    unregistered page instead of being answered. Orders, products and the
    page account are untouched. Used by the admin and by the page owner."""
    if not page.is_meta_connected and not page.meta_page_access_token and not page.meta_page_id:
        return {"status": "success", "message": "Meta was not connected.", "page_id": page.id,
                "is_meta_connected": False, "webhook_unsubscribed": False, "webhook_note": "not connected"}

    unsubscribed, note = False, "no stored token"
    if page.meta_page_id and page.meta_page_access_token:
        unsubscribed, note = unsubscribe_page_from_webhook(page.meta_page_id, page.meta_page_access_token)

    old_meta_page_id = page.meta_page_id
    page_repo.update_meta(db, page, _CLEARED_META_FIELDS)
    profile_picture_service.remove_for_page(db, page)
    invalidate_page_ref(old_meta_page_id)
    if notify:
        notification_service.resolve_page_watchers(db, page, f"meta-connected:{page.id}", "Disconnected")
        _notify_meta_problem(db, page, kind="meta_disconnected", severity="warning", label="Meta disconnected",
                             body="The Page was disconnected from Meta. The bot does not answer until it is connected again.")
    return {
        "status": "success",
        "message": f"Meta disconnected for '{page.page_name or page.page_username}'.",
        "page_id": page.id,
        "is_meta_connected": False,
        "webhook_unsubscribed": unsubscribed,
        "webhook_note": note,
    }


CLEARED_BUSINESS_FIELDS = {
    "meta_business_id": None,
    "meta_business_name": None,
    "meta_business_verification_status": None,
    "meta_business_primary_page_id": None,
}


def _owning_business_fields(businesses: list[dict] | None, meta_page_id: str) -> dict:
    """The Business Portfolio whose primary Page is this Page, else all None.
    Only a primary_page match is trusted — a user in several portfolios
    could otherwise get the wrong business attached to the page."""
    for b in businesses or []:
        primary = b.get("primary_page") or {}
        if str(primary.get("id")) == meta_page_id:
            return {
                "meta_business_id": str(b.get("id")),
                "meta_business_name": b.get("name"),
                "meta_business_verification_status": b.get("verification_status"),
                "meta_business_primary_page_id": meta_page_id,
            }
    return dict(CLEARED_BUSINESS_FIELDS)


_CLEARED_META_FIELDS = {
    "meta_app_id": None,
    "meta_app_secret": None,
    "meta_page_id": None,
    "meta_page_access_token": None,
    "meta_webhook_verify_token": None,
    "is_meta_connected": False,
    "meta_connection_verified_at": None,
    "meta_connected_via": None,
    "meta_connected_by_fb_user_id": None,
    "meta_disconnect_reason": None,
    "meta_disconnected_at": None,
    **CLEARED_BUSINESS_FIELDS,
}


def profile_picture_url(page: models.Page) -> str | None:
    """Relative URL of the page's stored Facebook photo, or None."""
    return profile_picture_service.public_url(page)


def bind_meta_page_oauth(db: Session, page: models.Page, meta_page_id: str, name: str | None,
                         link: str | None, page_token: str, fb_user_id: str,
                         businesses: list[dict] | None = None,
                         picture: dict | None = None) -> dict:
    """Attach a Facebook Page chosen by its owner (Facebook Login for Business)
    to their `pages` row. Returns {"status": "connected"|"error", "reason"?,
    "warning"?, "page_name"}. App-level credentials come from settings, so the
    per-page app id / secret / verify token stay NULL."""
    meta_page_id = str(meta_page_id)
    if page_repo.get_other_by_meta_page_id(db, meta_page_id, page.id):
        return {"status": "error", "reason": "page_taken", "page_name": name}

    previous = page.meta_page_id
    if previous and previous != meta_page_id and page.meta_page_access_token:
        unsubscribe_page_from_webhook(previous, page.meta_page_access_token)  # best effort

    page_repo.update_meta(db, page, {
        "meta_app_id": None,
        "meta_app_secret": None,
        "meta_webhook_verify_token": None,
        "meta_page_id": meta_page_id,
        "meta_page_access_token": page_token,
        "page_name": name,
        "page_url": link,
        "is_meta_connected": True,
        "meta_connection_verified_at": datetime.utcnow(),
        "meta_connected_via": "oauth",
        "meta_connected_by_fb_user_id": fb_user_id,
        "meta_disconnect_reason": None,
        "meta_disconnected_at": None,
        **_owning_business_fields(businesses, meta_page_id),
    })
    invalidate_page_ref(previous)
    invalidate_page_ref(meta_page_id)
    profile_picture_service.store_for_page(                       # never raises
        db, page, picture, lookup=lambda: get_page_picture(meta_page_id))

    subscribed, note = subscribe_page_to_webhook(meta_page_id, page_token)
    _notify_meta_connected(db, page)
    result = {"status": "connected", "page_name": name}
    if not subscribed:
        logger.warning(f"[META OAUTH] page={page.id} webhook subscribe failed: {note}")
        result["warning"] = "subscribe_failed"
    return result


def mark_meta_disconnected(meta_page_id: str, reason: str, *, erase_token: bool = False,
                           db: Session | None = None) -> int:
    """Meta stopped accepting this Page's token (or the user removed the app).
    The page stops answering and the owner sees `reason` with a Reconnect
    button. meta_page_id is kept so the owner can reconnect the same Page.
    Opens its own session when none is given. Returns rows changed."""
    from app.core.database import SessionLocal
    own = db is None
    db = db or SessionLocal()
    try:
        page = page_repo.get_by_meta_page_id(db, str(meta_page_id))
        if page is None:
            return 0
        changes = {
            "is_meta_connected": False,
            "meta_disconnect_reason": reason[:500],
            "meta_disconnected_at": datetime.utcnow(),
        }
        if erase_token:
            changes["meta_page_access_token"] = None
        page_repo.update_meta(db, page, changes)
        invalidate_page_ref(meta_page_id)
        logger.warning(f"[META] page={page.id} marked disconnected: {reason}")
        _notify_meta_problem(db, page, kind="meta_token_rejected", severity="critical", label="Meta stopped the Page",
                             body="Meta no longer accepts this Page's connection, so the bot cannot answer. "
                                  "The owner must connect the Page again.", reason=reason)
        return 1
    finally:
        if own:
            db.close()


def webhook_health(db: Session, page_id: uuid.UUID) -> dict:
    """Check Meta connection health by verifying the stored page access token.

    Checking /subscribed_apps requires Meta app review permissions
    (pages_manage_metadata, Page Public Content Access, etc.) that are not
    available to most apps. Instead, we validate the token via debug_token
    and report health based on token validity + connection state.
    """
    from app.integrations.meta_graph import debug_token as meta_debug_token
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    if not page.is_meta_connected or not page.meta_page_access_token or not page.meta_page_id:
        return {
            "page_id": str(page.id),
            "status": "not_connected",
            "message": "Meta is not connected yet.",
        }
    try:
        info = meta_debug_token(page.meta_page_access_token, settings.META_APP_ID, settings.META_APP_SECRET)
    except Exception as e:
        return {
            "page_id": str(page.id),
            "meta_page_id": page.meta_page_id,
            "status": "error",
            "message": str(e),
        }
    if not info.get("is_valid"):
        _notify_meta_problem(db, page, kind="meta_token_rejected", severity="critical", label="Meta token invalid",
                             body="The Page's access token is invalid or expired. The owner must connect the Page again.",
                             reason="debug_token: is_valid = false")
        return {
            "page_id": str(page.id),
            "meta_page_id": page.meta_page_id,
            "status": "token_invalid",
            "message": "Access token is invalid or expired. Update credentials.",
            "token_info": info,
        }
    return {
        "page_id": str(page.id),
        "meta_page_id": page.meta_page_id,
        "status": "healthy",
        "message": "Token is valid — Meta connection is active.",
        "token_info": info,
    }


def delete_own_account(db: Session, page: models.Page, password: str, confirm_name: str) -> dict:
    """The Page owner deletes their own account and everything stored for it, immediately.
    Needs the password and the Page's name typed exactly (case ignored). A paid
    subscription that is still running is forfeited. Only after the admin approved the owner's request."""
    from app.core import auth  # noqa: PLC0415
    from app.modules.pages.services import deletion_request_service  # noqa: PLC0415

    if not deletion_request_service.is_approved(db, page.id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Deleting the account needs approval first. Send a deletion request in Privacy & data.")
    if not auth.verify_password(password or "", page.page_password_hash or ""):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="The password is not correct.")
    expected = (page.page_name or page.page_username or "").strip().lower()
    if not expected or (confirm_name or "").strip().lower() != expected:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Type the Page name exactly as shown to confirm.")
    return delete_page(db, page.id)


def delete_page(db: Session, page_id: uuid.UUID, admin: models.Admin | None = None) -> dict:
    """Delete a page and ALL of its data.

    Order: leave Meta (best-effort webhook unsubscribe, stored token forgotten) →
    business profile → the page row (every page_id foreign key cascades: products,
    orders, order groups, sessions, checkout info, stock requests, uploads, account,
    purchases, periods, ledger, costs) → what has no foreign key: webhook events,
    conversation log files and Redis / in-process caches → the profile photo.
    The counts are returned and written to the audit log."""
    from app.modules.pages.services import page_cleanup  # noqa: PLC0415

    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    page_name = page.page_name
    meta_page_id = page.meta_page_id
    page_username = page.page_username
    photo = page.profile_picture

    meta = disconnect_meta_for_page(db, page, notify=False)   # clears meta_page_id + token; photo removed too

    # Orders point at products, so the page's rows go children-first before the page row
    # (a plain page delete fails once the page has any order).
    from app.modules.billing.services import subscription_lifecycle_service  # noqa: PLC0415
    wiped = subscription_lifecycle_service.wipe_page_data(db, page_id)
    bp_deleted = business_profile_repo.delete_by_page_id(db, page_id)
    db.commit()

    db.expire_all()
    page = page_repo.get_by_id(db, page_id)
    db.delete(page)
    db.commit()
    profile_picture_service._delete_file(photo, db)

    traces = page_cleanup.purge_page_traces(
        db, page_id=page_id, meta_page_id=meta_page_id, page_username=page_username,
    )
    invalidate_page_ref(meta_page_id)

    cascade = {"business_profile": bp_deleted, **wiped, **traces,
               "meta_webhook_unsubscribed": meta.get("webhook_unsubscribed", False)}
    logger.warning("[AUDIT] page deleted page_id=%s name=%r by=%s cascade=%s",
                   page_id, page_name, getattr(admin, "email", None) or "page owner", cascade)
    list_cache.bump("admin")
    return {
        "status": "success",
        "message": f"Page '{page_name}' and all of its data deleted",
        "cascade": cascade,
    }
