"""Single OpenAI entry point.

Every OpenAI call in the app goes through this module. Callers use
`get_client()` and then invoke the SDK as usual, or wrap latency-
sensitive calls with `call_openai(fn)` to route through the S9.M3
circuit breaker.

Why route through here:
- Connection pooling — one shared HTTP client instead of per-caller instances.
- Single choke point for the S9.M3 circuit breaker (>2s timeout / 3
  consecutive errors → 60s open). Enforced via `call_openai`.
- Single choke point for the bot's AI calls (the decision and shop answers).
- Single choke point for the S6.M16 subscription gate — callers wrap the
  request in `with subscription_context(page_id):` and `call_openai` refuses
  any page whose PageAccount.subscription_state != "active".
"""
import hashlib
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Optional, TypeVar

import httpx2
from openai import DefaultHttpxClient, OpenAI

from app.constants import SubscriptionState
from app.core.circuit_breaker import CircuitBreaker, CircuitOpenError
from app.integrations import ai_health, ai_key_store

_client: OpenAI | None = None
_client_fingerprint: str | None = None
_client_lock = threading.Lock()

# S9.M3 — per-process breaker guarding every latency-sensitive OpenAI
# call. Threshold + cool-down match the plan's section-1 non-negotiable.
openai_breaker = CircuitBreaker(
    name="openai",
    failure_threshold=3,
    open_seconds=60.0,
)

# S9.M3 — per-call timeout. Any OpenAI call that runs longer than this
# is aborted and counted as a failure. Match the plan's ">2s timeout"
# rule.
OPENAI_CALL_TIMEOUT_S: float = 2.0

T = TypeVar("T")


# S6.M16 — subscription gate. Every LLM call must be inside a
# `subscription_context(page_id)` block. `call_openai` reads the ContextVar,
# looks up the PageAccount, and refuses any state other than "active".
# Callers with no page context (bootstrap / admin ops that don't bill a
# specific page) can still invoke via `subscription_context(None)` — this
# is treated as an unmetered call and allowed.
_current_page_id: ContextVar[Optional[uuid.UUID]] = ContextVar(
    "_current_page_id", default=None
)
_context_explicitly_set: ContextVar[bool] = ContextVar(
    "_context_explicitly_set", default=False
)


class NoActiveSubscriptionError(RuntimeError):
    """Raised when a per-page LLM call is attempted but the page's
    subscription is not ACTIVE. Caught by messenger / enrichment paths
    and converted into a Bangla halt/grace reply or a job-skip."""


@contextmanager
def subscription_context(page_id: Optional[uuid.UUID]):
    """Bind a page_id to the current asyncio task / thread for the duration
    of a block, AND fail fast if the page's subscription is not ACTIVE.

    The upfront check catches every LLM path — `call_openai` wrappers AND
    direct `get_client()` users — because a raise here prevents the block
    from running at all. Callers must handle `NoActiveSubscriptionError`.

    Pass `None` explicitly for admin / bootstrap paths that legitimately
    call the LLM without billing a page. Nested contexts inherit the
    innermost binding.
    """
    tok = _current_page_id.set(page_id)
    tok_set = _context_explicitly_set.set(True)
    try:
        _check_subscription_active()
        yield
    finally:
        _current_page_id.reset(tok)
        _context_explicitly_set.reset(tok_set)


def _check_subscription_active() -> None:
    """Enforce the S6.M16 gate. No-op when no context is set (legacy call
    sites — will be migrated). Raises NoActiveSubscriptionError otherwise."""
    if not _context_explicitly_set.get():
        return
    page_id = _current_page_id.get()
    if page_id is None:
        return
    # Local import — avoids circular dep with billing service at module load.
    from app.core.database import SessionLocal
    from app.modules.billing.services import page_account_service

    db = SessionLocal()
    try:
        acc = page_account_service.get_for_page(db, page_id)
    finally:
        db.close()
    if acc is None or acc.subscription_state != SubscriptionState.ACTIVE:
        state = acc.subscription_state if acc else "no_account"
        raise NoActiveSubscriptionError(
            f"Page {page_id} has no active subscription (state={state})"
        )


class _ObservedHttpClient(DefaultHttpxClient):
    """The SDK's own HTTP client, plus a report of every answer to the AI API health tracker."""

    def send(self, request, **kwargs):
        try:
            response = super().send(request, **kwargs)
        except httpx2.TransportError:
            ai_health.observe_transport_error()
            raise
        code = None
        if response.status_code == 429 and response.is_closed:
            try:
                code = (response.json().get("error") or {}).get("code")
            except Exception:  # noqa: BLE001 — an unreadable body is just "no code"
                code = None
        ai_health.observe_response(response.status_code, code)
        return response


class AiNotConfiguredError(CircuitOpenError):
    """No OpenAI key is active (none added in the AI API section, or the stored one cannot be read).

    A CircuitOpenError on purpose: every place that already falls back when OpenAI is unavailable
    (the bot's fallback reply, search, enrichment) handles this the same way."""


def get_client() -> OpenAI:
    """The shared client for the active key. Rebuilt only when the key changes (and the breaker is reset then)."""
    global _client, _client_fingerprint
    key = ai_key_store.get_active_key()
    if not key:
        raise AiNotConfiguredError("No OpenAI key is active. Add one in the admin panel: AI API.")
    fingerprint = hashlib.sha256(key.encode()).hexdigest()[:16]
    with _client_lock:
        if _client is None or fingerprint != _client_fingerprint:
            _client, _client_fingerprint = OpenAI(api_key=key, http_client=_ObservedHttpClient()), fingerprint
            openai_breaker.reset()
        return _client


def get_client_with_timeout(timeout_s: float = OPENAI_CALL_TIMEOUT_S, max_retries: int | None = None) -> OpenAI:
    """SDK helper — returns a per-call-timeout view of the shared client."""
    if max_retries is None:
        return get_client().with_options(timeout=timeout_s)
    return get_client().with_options(timeout=timeout_s, max_retries=max_retries)


def call_openai(fn: Callable[[], T], *,
                timeout_s: float = OPENAI_CALL_TIMEOUT_S,
                critical: bool = False) -> T:
    """Guard `fn` (a zero-arg lambda that runs a single OpenAI SDK call)
    behind the circuit breaker.

    Args:
        critical: True for webhook-path calls (intent classify).

    Raises:
        CircuitOpenError: breaker is open.
    """
    _check_subscription_active()
    if openai_breaker.is_open():
        raise CircuitOpenError(
            f"OpenAI circuit breaker is open — cool-down in progress"
        )
    try:
        result = fn()
    except Exception:
        openai_breaker.record_failure()
        raise
    openai_breaker.record_success()
    return result


__all__ = [
    "get_client",
    "get_client_with_timeout",
    "call_openai",
    "openai_breaker",
    "CircuitOpenError",
    "OPENAI_CALL_TIMEOUT_S",
    "subscription_context",
    "NoActiveSubscriptionError",
    "AiNotConfiguredError",
]
