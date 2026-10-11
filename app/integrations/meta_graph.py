"""Meta (Facebook Graph API) integration.

Every Meta Graph HTTP call should go through helpers in this module. Direct
inline `graph.facebook.com` fetches elsewhere are legacy and will migrate
into this file over time.
"""

import httpx
from fastapi import HTTPException, status

from app.core.settings import settings


def _graph_url(path: str) -> str:
    """Versioned Graph API URL; the version comes from META_GRAPH_API_VERSION."""
    return f"https://graph.facebook.com/{settings.META_GRAPH_API_VERSION}/{path.lstrip('/')}"


def _meta_error_message(resp) -> str:
    """Extract error message from Meta API response."""
    try:
        return resp.json().get("error", {}).get("message") or f"HTTP {resp.status_code}"
    except Exception:
        return f"HTTP {resp.status_code}"


# S4.M7 — Meta-approved message tags for outside-24h sends. Kept as a
# module constant so the caller can validate before we build the payload.
VALID_MESSAGE_TAGS = {
    "CONFIRMED_EVENT_UPDATE",
    "POST_PURCHASE_UPDATE",
    "ACCOUNT_UPDATE",
}


def send_text_from_page(page_id: str, access_token: str, recipient_psid: str, text: str,
                        message_tag: str | None = None) -> dict:
    """Send a text message from a page to a person via the Send API.

    Inside the 24-h window: messaging_type=RESPONSE (default).
    Outside the 24-h window: caller must supply message_tag; we switch to
    messaging_type=MESSAGE_TAG and include the tag in the payload. Passing
    an unrecognised tag raises 400 rather than letting Meta reject it later.
    Raises HTTPException on transport / API failure so routers can propagate.
    """
    url = _graph_url(f"{page_id}/messages")
    if message_tag:
        if message_tag not in VALID_MESSAGE_TAGS:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail=f"Unknown Meta message tag: '{message_tag}'.")
        payload = {
            "recipient": {"id": recipient_psid},
            "messaging_type": "MESSAGE_TAG",
            "tag": message_tag,
            "message": {"text": text},
        }
    else:
        payload = {
            "recipient": {"id": recipient_psid},
            "messaging_type": "RESPONSE",
            "message": {"text": text},
        }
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


def valid_webhook_signature(raw: bytes, signature_header: str, app_secret: str) -> bool:
    """HMAC-SHA256 verification for Meta webhook payloads."""
    import hmac
    import hashlib
    if not app_secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw, hashlib.sha256).hexdigest()
    provided = signature_header.split("=", 1)[1]
    return hmac.compare_digest(expected, provided)


def fetch_meta_page(access_token: str, page_id: str = None) -> dict:
    """Verify the page connection and return its info (id, name, ...).

    Uses the given page id, or '/me' if blank.
    Raises HTTPException on failure with human-readable error message.
    """
    if not access_token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The Meta page access token is required to connect the page."
        )
    target = page_id if page_id else "me"
    url = _graph_url(target)
    params = {"fields": "id,name,link", "access_token": access_token}
    try:
        with httpx.Client(timeout=15) as client:
            resp = client.get(url, params=params)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Could not reach Meta (Facebook). Please check the connection and try again. ({e})"
        )
    if resp.status_code != 200:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Meta connection failed — the Facebook page credentials may be invalid or expired. ({_meta_error_message(resp)})"
        )
    return resp.json()


def debug_token(access_token: str, app_id: str, app_secret: str) -> dict:
    """Call Meta's debug_token API and return a normalised token info dict.

    Returns:
        type        — "PAGE" or "USER"
        is_valid    — bool
        is_permanent — True if expires_at == 0 (never expires)
        expires_at  — raw Unix timestamp from Meta (0 = never)
        scopes      — list of granted permissions
        error       — present only on failure
    """
    app_token = f"{app_id}|{app_secret}"
    url = _graph_url("debug_token")
    params = {"input_token": access_token, "access_token": app_token}
    try:
        with httpx.Client(timeout=15) as client:
            resp = client.get(url, params=params)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Could not reach Meta to debug token. ({e})"
        )
    body = resp.json()
    if resp.status_code != 200 or "data" not in body:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Meta token debug failed. ({_meta_error_message(resp)})"
        )
    d = body["data"]
    return {
        "type": d.get("type", "UNKNOWN"),
        "is_valid": d.get("is_valid", False),
        "is_permanent": d.get("expires_at", 1) == 0,
        "expires_at": d.get("expires_at", None),
        "scopes": d.get("scopes", []),
    }


def get_subscribed_apps(page_id: str, access_token: str) -> dict:
    """S4.M2 — read the Meta subscribed_apps endpoint for a page.

    Returns:
      subscribed        — bool (any app row present)
      subscribed_fields — list[str] (union across all subscribed apps)
      apps              — raw list from Meta for admin inspection
      error             — present only on failure
    """
    url = _graph_url(f"{page_id}/subscribed_apps")
    params = {"access_token": access_token}
    try:
        with httpx.Client(timeout=15) as client:
            resp = client.get(url, params=params)
    except Exception as e:
        return {"subscribed": False, "subscribed_fields": [], "apps": [], "error": str(e)}
    body = resp.json() if resp.content else {}
    if resp.status_code != 200:
        return {
            "subscribed": False,
            "subscribed_fields": [],
            "apps": [],
            "error": _meta_error_message(resp),
        }
    apps = body.get("data", []) or []
    fields: set[str] = set()
    for a in apps:
        for f in a.get("subscribed_fields") or []:
            fields.add(f)
    return {
        "subscribed": bool(apps),
        "subscribed_fields": sorted(fields),
        "apps": apps,
    }


def subscribe_page_to_webhook(page_id: str, access_token: str):
    """Best-effort: subscribe the page to the webhook fields the orchestrator
    actually handles (messages, postbacks, delivery/read receipts, referrals).

    Returns (success: bool, message: str).
    """
    try:
        url = _graph_url(f"{page_id}/subscribed_apps")
        subscribed_fields = (
            "messages,messaging_postbacks,message_deliveries,"
            "message_reads,messaging_referrals"
        )
        params = {"subscribed_fields": subscribed_fields, "access_token": access_token}
        with httpx.Client(timeout=15) as client:
            resp = client.post(url, params=params)
        if resp.status_code == 200 and resp.json().get("success"):
            return True, "subscribed to the 'messages' webhook"
        return False, _meta_error_message(resp)
    except Exception as e:
        return False, str(e)


def unsubscribe_page_from_webhook(page_id: str, access_token: str):
    """Best-effort: remove this app from the page's webhook subscriptions
    (DELETE /{page-id}/subscribed_apps). Returns (success: bool, message: str)."""
    try:
        url = _graph_url(f"{page_id}/subscribed_apps")
        with httpx.Client(timeout=15) as client:
            resp = client.delete(url, params={"access_token": access_token})
        if resp.status_code == 200 and resp.json().get("success"):
            return True, "unsubscribed from the page's webhook"
        return False, _meta_error_message(resp)
    except Exception as e:
        return False, str(e)

