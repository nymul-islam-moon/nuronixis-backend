import uuid
from datetime import datetime
from typing import Optional
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models, schemas
from app.core import auth
from app.integrations.meta_graph import fetch_meta_page, subscribe_page_to_webhook, get_subscribed_apps
from app.modules.pages.repositories import page_repo, page_operator_repo, business_profile_repo


# ── Cross-module read helpers (module-boundary rule 2) ─────────────────────
# Other modules import from here instead of reaching into
# modules.pages.repositories.* directly. Keep these thin — just pass through.

def get_page(db: Session, page_id: uuid.UUID) -> Optional[models.Page]:
    return page_repo.get_by_id(db, page_id)


def get_page_or_404(db: Session, page_id: uuid.UUID) -> models.Page:
    p = page_repo.get_by_id(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    return p


def list_pages(db: Session) -> list[models.Page]:
    return page_repo.list_all(db)


def get_page_by_username(db: Session, page_username: str) -> Optional[models.Page]:
    """Auth uses this for page-owner login."""
    return page_operator_repo.get_page_by_username(db, page_username)


def get_page_by_meta_id(db: Session, meta_page_id: str) -> Optional[models.Page]:
    """Bot webhook uses this to resolve incoming events to a page."""
    return page_repo.get_by_meta_page_id(db, meta_page_id)


def get_business_profile(db: Session, page_id: uuid.UUID) -> Optional[models.BusinessProfile]:
    """S8.M11 cross-module: admin order-review reads max_delivery_days."""
    return page_operator_repo.get_business_profile(db, page_id)


def toggle_llm(db: Session, page_id: uuid.UUID) -> models.Page:
    """Flip llm_enabled on a page. 404 if the page doesn't exist."""
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    page_repo.set_llm_enabled(db, page, not page.llm_enabled)
    return page


# ── Admin-triggered password reset (S2.M2 pivoted) ────────────────────────

# 12-char alphanumeric, no ambiguous chars (0/O/1/l/I). Long enough to be
# safe against online brute force, short enough for the admin to relay
# manually.
_RESET_PW_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"


def _generate_temp_password(length: int = 12) -> str:
    import secrets
    return "".join(secrets.choice(_RESET_PW_ALPHABET) for _ in range(length))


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
    new_password = _generate_temp_password()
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

def bulk_action(db: Session, action: str, page_ids: list[uuid.UUID],
                admin: models.Admin) -> dict:
    """Apply one action across many pages. Missing / unauthorized ids are
    reported per-id so the UI can show partial success.

    Supported actions: 'delete', 'enable_llm', 'disable_llm'. ('activate' /
    'deactivate' from the plan text map to enable_llm / disable_llm since
    there is no separate page-active column today.)
    """
    action = (action or "").lower().strip()
    if action not in ("delete", "enable_llm", "disable_llm"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Unknown bulk action: '{action}'")

    succeeded: list[str] = []
    failed: list[dict] = []
    for pid in page_ids:
        page = page_repo.get_by_id(db, pid)
        if not page:
            failed.append({"page_id": str(pid), "error": "not_found"})
            continue
        try:
            if action == "delete":
                delete_page(db, pid, admin)
            elif action == "enable_llm":
                if not page.is_meta_connected:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Meta not connected",
                    )
                from app.modules.billing.services import page_account_service
                acc = page_account_service.get_for_page(db, page.id)
                if acc is None or acc.subscription_state != "active":
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="No active subscription",
                    )
                page_repo.set_llm_enabled(db, page, True)
            else:  # disable_llm
                page_repo.set_llm_enabled(db, page, False)
            succeeded.append(str(pid))
        except HTTPException as exc:
            failed.append({"page_id": str(pid), "error": exc.detail})
        except Exception as exc:  # defensive — service should not leak
            failed.append({"page_id": str(pid), "error": str(exc)})

    return {
        "action": action,
        "succeeded_count": len(succeeded),
        "failed_count": len(failed),
        "succeeded": succeeded,
        "failed": failed,
    }


def register_page(db: Session, data: schemas.PageCreate,
                  admin: models.Admin) -> dict:
    """Register a page without Meta or business profile. Meta is connected separately via connect_meta().
    Business profile is set by page owner after login. Page starts with empty BusinessProfile."""
    if page_repo.get_by_username(db, data.page_username):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Page username already exists",
        )

    page = models.Page(
        page_username=data.page_username,
        page_password_hash=auth.hash_password(data.page_password),
        is_meta_connected=False,
    )
    page = page_repo.create(db, page)

    # Create empty BusinessProfile — page owner fills it in after login
    business_profile = models.BusinessProfile(page_id=page.id)
    db.add(business_profile)
    db.commit()
    db.refresh(business_profile)

    return {
        "status": "success",
        "message": f"Page '{data.page_username}' registered. Page owner will complete business profile after login.",
        "page_id": page.id,
        "page_username": page.page_username,
        "is_meta_connected": False,
    }


def connect_meta(db: Session, page_id: uuid.UUID, data: schemas.PageMetaConnect,
                 admin: models.Admin) -> dict:
    """Connect Meta credentials to an existing page. Calls Graph API to verify the
    access token and fetch the real Facebook page name + page ID, then subscribes
    the page to the messages webhook."""
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    page_info = fetch_meta_page(data.meta_page_access_token)
    meta_page_name = page_info.get("name")
    meta_page_id = page_info.get("id")
    meta_page_url = page_info.get("link")

    # Auto-enable LLM if a subscription is already active. Mirrors the
    # symmetric hook in subscription_service.assign_subscription — whichever
    # of (Meta connect, subscription assign) happens second flips the toggle.
    from app.modules.billing.services import page_account_service
    acc = page_account_service.get_for_page(db, page.id)
    auto_enable_llm = (acc is not None and acc.subscription_state == "active")

    page_repo.update_meta(db, page, {
        "meta_app_id": data.meta_app_id,
        "meta_app_secret": data.meta_app_secret,
        "meta_page_id": meta_page_id,
        "meta_page_access_token": data.meta_page_access_token,
        "meta_webhook_verify_token": data.meta_webhook_verify_token,
        "page_name": meta_page_name,
        "page_url": meta_page_url,
        "is_meta_connected": True,
        "meta_connection_verified_at": datetime.utcnow(),
        **({"llm_enabled": True} if auto_enable_llm and not page.llm_enabled else {}),
    })

    webhook_subscribed, webhook_note = subscribe_page_to_webhook(meta_page_id, data.meta_page_access_token)

    return {
        "status": "success",
        "message": f"Meta connected for '{meta_page_name}'.",
        "page_id": page.id,
        "page_name": meta_page_name,
        "meta_page_id": meta_page_id,
        "is_meta_connected": True,
        "webhook_subscribed": webhook_subscribed,
        "webhook_note": webhook_note,
    }


def webhook_health(db: Session, page_id: uuid.UUID) -> dict:
    """S4.M2 — check whether the page is currently subscribed to Meta's
    'messages' webhook. If the page isn't Meta-connected yet, returns
    status="not_connected" without calling Graph."""
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    if not page.is_meta_connected or not page.meta_page_access_token or not page.meta_page_id:
        return {
            "page_id": str(page.id),
            "status": "not_connected",
            "message": "Meta is not connected yet. Use POST /admin/pages/{id}/meta first.",
        }
    result = get_subscribed_apps(page.meta_page_id, page.meta_page_access_token)
    if result.get("error"):
        return {
            "page_id": str(page.id),
            "meta_page_id": page.meta_page_id,
            "status": "error",
            "message": result["error"],
        }
    subscribed = result["subscribed"]
    has_messages = "messages" in result["subscribed_fields"]
    if subscribed and has_messages:
        status_key = "healthy"
        message = "Subscribed to 'messages' — webhook flow is live."
    elif subscribed and not has_messages:
        status_key = "missing_messages_field"
        message = "App is subscribed but not on the 'messages' field. Re-run Connect/Reconnect Meta."
    else:
        status_key = "not_subscribed"
        message = "Page is not subscribed to any webhook. Re-run Connect/Reconnect Meta."
    return {
        "page_id": str(page.id),
        "meta_page_id": page.meta_page_id,
        "status": status_key,
        "message": message,
        "subscribed_fields": result["subscribed_fields"],
        "apps": result["apps"],
    }


def delete_page(db: Session, page_id: uuid.UUID, admin: models.Admin) -> dict:
    """Delete a page and cascade its children (business_profile → page)."""
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    bp_deleted = business_profile_repo.delete_by_page_id(db, page_id)
    db.commit()

    page_name = page.page_name
    db.delete(page)
    db.commit()

    return {
        "status": "success",
        "message": f"Page '{page_name}' deleted",
        "cascade": {
            "business_profile": bp_deleted,
        },
    }
