"""Meta (Facebook Graph API) utilities."""

import httpx
from fastapi import HTTPException, status


def _meta_error_message(resp) -> str:
    """Extract error message from Meta API response."""
    try:
        return resp.json().get("error", {}).get("message") or f"HTTP {resp.status_code}"
    except Exception:
        return f"HTTP {resp.status_code}"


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
    url = f"https://graph.facebook.com/v25.0/{target}"
    params = {"fields": "id,name", "access_token": access_token}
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


def subscribe_page_to_webhook(page_id: str, access_token: str):
    """Best-effort: subscribe the page to the app's 'messages' webhook field.

    Returns (success: bool, message: str).
    """
    try:
        url = f"https://graph.facebook.com/v25.0/{page_id}/subscribed_apps"
        params = {"subscribed_fields": "messages", "access_token": access_token}
        with httpx.Client(timeout=15) as client:
            resp = client.post(url, params=params)
        if resp.status_code == 200 and resp.json().get("success"):
            return True, "subscribed to the 'messages' webhook"
        return False, _meta_error_message(resp)
    except Exception as e:
        return False, str(e)
