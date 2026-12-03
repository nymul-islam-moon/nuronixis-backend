"""Meta platform callbacks: deauthorize and user data deletion.

Both receive a `signed_request` (base64url signature "." base64url JSON
payload, HMAC-SHA256 with the app secret). The payload's `user_id` is the
Facebook user who removed the app or asked for deletion — the same id stored
in pages.meta_connected_by_fb_user_id when they connected a Page.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from datetime import datetime

from sqlalchemy.orm import Session

from app import models
from app.modules.pages.repositories import meta_deletion_repo, page_repo
from app.modules.admin.services import notification_service
from app.modules.pages.services import page_service

DEAUTH_REASON = "Facebook user removed the Nuronixis app"
DELETION_REASON = "Facebook user asked Meta to delete their Nuronixis data"


class SignedRequestError(ValueError):
    pass


def _b64url_decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def parse_signed_request(signed_request: str | None, app_secret: str | None) -> dict:
    if not signed_request or not app_secret or signed_request.count(".") != 1:
        raise SignedRequestError("malformed signed_request")
    sig_part, payload_part = signed_request.split(".", 1)
    try:
        signature = _b64url_decode(sig_part)
        payload = json.loads(_b64url_decode(payload_part))
    except Exception as exc:  # noqa: BLE001
        raise SignedRequestError("undecodable signed_request") from exc
    if str(payload.get("algorithm", "")).upper() != "HMAC-SHA256":
        raise SignedRequestError("unexpected algorithm")
    expected = hmac.new(app_secret.encode(), payload_part.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(signature, expected):
        raise SignedRequestError("bad signature")
    if not payload.get("user_id"):
        raise SignedRequestError("missing user_id")
    return payload


def _disconnect_user_pages(db: Session, fb_user_id: str, reason: str) -> int:
    count = 0
    for page in page_repo.list_by_connected_fb_user(db, str(fb_user_id)):
        if page.meta_page_id:
            page_service.mark_meta_disconnected(page.meta_page_id, reason, erase_token=True, db=db)
        else:
            page_repo.update_meta(db, page, {"is_meta_connected": False, "meta_page_access_token": None})
        count += 1
    return count


def handle_deauthorize(db: Session, fb_user_id: str) -> int:
    return _disconnect_user_pages(db, fb_user_id, DEAUTH_REASON)


def create_deletion_request(db: Session, fb_user_id: str) -> models.MetaDeletionRequest:
    """Disconnect + erase tokens now; the ARQ job finishes the rest."""
    affected = _disconnect_user_pages(db, fb_user_id, DELETION_REASON)
    req = models.MetaDeletionRequest(
        confirmation_code=secrets.token_hex(8), fb_user_id=str(fb_user_id),
        status="pending", pages_affected=affected,
    )
    req = meta_deletion_repo.add(db, req)
    notification_service.raise_notice(
        db, notification_service.ADMIN, kind="meta_data_deletion", category="requests", severity="info",
        label="Meta data deletion", title=f"Meta data deletion request · {affected} Page{'s' if affected != 1 else ''}",
        body="A Facebook user asked Meta to delete their data. Their Pages were disconnected and the stored "
             "tokens erased; the rest is finished automatically.",
        link="/console/notifications", dedupe_key=f"meta-deletion:{req.id}",
        details={"Confirmation code": req.confirmation_code, "Pages affected": affected})
    return req


def complete_deletion_request(db: Session, request_id: str) -> None:
    """Remove the remaining Meta-derived link (the Facebook user id) from
    every page that user connected, then mark the request completed."""
    req = meta_deletion_repo.get_by_id(db, request_id)
    if req is None or req.status == "completed":
        return
    for page in page_repo.list_by_connected_fb_user(db, req.fb_user_id):
        page_repo.update_meta(db, page, {"meta_connected_by_fb_user_id": None, "meta_page_access_token": None,
                                         **page_service.CLEARED_BUSINESS_FIELDS})
    req.status = "completed"
    req.completed_at = datetime.utcnow()
    db.commit()
    notification_service.resolve(db, notification_service.ADMIN, f"meta-deletion:{req.id}", "Completed")


def get_deletion_status(db: Session, code: str) -> models.MetaDeletionRequest | None:
    if not code:
        return None
    return meta_deletion_repo.get_by_code(db, code)


async def meta_data_deletion_task(ctx, request_id: str) -> None:
    """ARQ job queued by POST /api/meta/data-deletion."""
    import asyncio
    from app.core.database import SessionLocal

    def _run():
        db = SessionLocal()
        try:
            complete_deletion_request(db, request_id)
        finally:
            db.close()

    await asyncio.to_thread(_run)
