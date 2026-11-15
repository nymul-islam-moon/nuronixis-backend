"""Classify OpenAI answers and probe a key with one tiny request.

The only place (with openai_client) that touches the OpenAI SDK for key checks. Messages are fixed strings,
never the raw error text, so a key can never leak into the panel or the logs.
"""
from __future__ import annotations

import logging

import openai
from openai import OpenAI

logger = logging.getLogger(__name__)

PROBE_MODEL = "text-embedding-3-small"
PROBE_TIMEOUT_S = 8.0


class AiStatus:
    UNKNOWN = "unknown"
    WORKING = "working"
    INVALID_KEY = "invalid_key"
    NO_CREDIT = "no_credit"
    RATE_LIMITED = "rate_limited"
    PROVIDER_DOWN = "provider_down"
    OTHER = "other"

    DEFINITE_ERRORS = (INVALID_KEY, NO_CREDIT)    # raise the alarm at once
    ALL = (UNKNOWN, WORKING, INVALID_KEY, NO_CREDIT, RATE_LIMITED, PROVIDER_DOWN, OTHER)


_DETAIL = {
    AiStatus.WORKING: "The key works.",
    AiStatus.INVALID_KEY: "OpenAI rejected the key (invalid, revoked or not allowed).",
    AiStatus.NO_CREDIT: "The OpenAI account has no credit left or reached its spending limit.",
    AiStatus.RATE_LIMITED: "OpenAI is rate limiting this key right now.",
    AiStatus.PROVIDER_DOWN: "Could not reach OpenAI or OpenAI had a server error.",
    AiStatus.OTHER: "OpenAI returned an unexpected error.",
}


def detail_for(status: str) -> str:
    return _DETAIL.get(status, "")


def classify_http(status_code: int, error_code: str | None = None) -> str:
    """HTTP answer of OpenAI -> AiStatus. `error_code` is the `error.code` field of the body, if any."""
    if 200 <= status_code < 300:
        return AiStatus.WORKING
    if status_code in (401, 403):
        return AiStatus.INVALID_KEY
    if status_code == 429:
        return AiStatus.NO_CREDIT if error_code == "insufficient_quota" else AiStatus.RATE_LIMITED
    if status_code >= 500 or status_code == 408:
        return AiStatus.PROVIDER_DOWN
    return AiStatus.OTHER


def classify_exception(exc: BaseException) -> str:
    if isinstance(exc, openai.AuthenticationError | openai.PermissionDeniedError):
        return AiStatus.INVALID_KEY
    if isinstance(exc, openai.RateLimitError):
        return classify_http(429, getattr(exc, "code", None))
    if isinstance(exc, openai.APIStatusError):
        return classify_http(exc.status_code, getattr(exc, "code", None))
    if isinstance(exc, openai.APIConnectionError):    # includes timeouts
        return AiStatus.PROVIDER_DOWN
    return AiStatus.OTHER


def probe(api_key: str) -> tuple[str, str]:
    """One tiny embedding request with this key. Returns (AiStatus, short detail)."""
    try:
        OpenAI(api_key=api_key, timeout=PROBE_TIMEOUT_S, max_retries=0).embeddings.create(
            model=PROBE_MODEL, input=["ping"])
        status = AiStatus.WORKING
    except Exception as exc:  # noqa: BLE001 — every failure is classified, none escapes
        status = classify_exception(exc)
        logger.info("[AI-CHECK] probe failed: %s -> %s", type(exc).__name__, status)
    return status, detail_for(status)
