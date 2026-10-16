"""Cloudflare Turnstile check for the login routes. Off when
TURNSTILE_SECRET_KEY is empty (local development)."""
from fastapi import HTTPException, Request, status

from app.integrations import turnstile


def require_human(request: Request, token: str | None) -> None:
    if not turnstile.enabled():
        return
    ip = request.client.host if request.client else None
    try:
        ok = turnstile.verify(token, ip)
    except turnstile.TurnstileUnavailable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="The human check is unavailable right now. Please try again in a minute.")
    if not ok:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Please complete the human check and try again.")
