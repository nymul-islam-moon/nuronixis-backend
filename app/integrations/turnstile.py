"""N68 — Cloudflare Turnstile server-side check.

https://developers.cloudflare.com/turnstile/get-started/server-side-validation/
"""
from __future__ import annotations

import logging

import httpx

from app.core.settings import settings

logger = logging.getLogger(__name__)
VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


class TurnstileUnavailable(Exception):
    """Cloudflare could not be reached — not the visitor's fault."""


def enabled() -> bool:
    return bool(settings.TURNSTILE_SECRET_KEY)


def verify(token: str | None, ip: str | None) -> bool:
    """True when Cloudflare confirms the token. Raises TurnstileUnavailable on
    network trouble so the caller can answer 503 instead of counting a failure."""
    if not token:
        return False
    try:
        resp = httpx.post(VERIFY_URL, timeout=5, data={
            "secret": settings.TURNSTILE_SECRET_KEY, "response": token, **({"remoteip": ip} if ip else {}),
        })
        body = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("[TURNSTILE] verify unavailable: %s", type(exc).__name__)
        raise TurnstileUnavailable() from exc
    if not body.get("success"):
        logger.info("[TURNSTILE] rejected: %s", body.get("error-codes"))
    return bool(body.get("success"))
