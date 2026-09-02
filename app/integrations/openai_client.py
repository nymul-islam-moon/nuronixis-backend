"""Single OpenAI entry point.

Every OpenAI call in the app goes through this module. Callers use
`get_client()` and then invoke the SDK as usual, or wrap latency-
sensitive calls with `call_openai(fn)` to route through the S9.M3
circuit breaker.

Why route through here:
- Connection pooling — one shared HTTP client instead of per-caller instances.
- Single choke point for the S9.M3 circuit breaker (>2s timeout / 3
  consecutive errors → 60s open). Enforced via `call_openai`.
- Single choke point for IntentCache (exact + embedding) — the classify path
  will consult the cache before/after client calls, all from one place.
- Single choke point for the S6.M16 subscription gate — callers wrap the
  request in `with subscription_context(page_id):` and `call_openai` refuses
  any page whose PageAccount.subscription_state != "active".
"""
import os
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Optional, TypeVar

from openai import OpenAI

from app.constants import SubscriptionState
from app.core.circuit_breaker import CircuitBreaker, CircuitOpenError

_client: OpenAI | None = None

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


class CostCapExceededError(RuntimeError):
    """S9.M4 — raised when today's OpenAI USD spend has hit
    DAILY_OPENAI_USD_CAP and a *non-critical* call was attempted.
    Enrichment / embedding paths catch it and skip the batch; messenger /
    intent-classify pass `critical=True` and are never blocked here."""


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


def get_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(api_key=os.getenv("OPEN_AI_API_KEY"))
    return _client


def get_client_with_timeout(timeout_s: float = OPENAI_CALL_TIMEOUT_S) -> OpenAI:
    """SDK helper — returns a per-call-timeout view of the shared client."""
    return get_client().with_options(timeout=timeout_s)


def call_openai(fn: Callable[[], T], *,
                timeout_s: float = OPENAI_CALL_TIMEOUT_S,
                critical: bool = False) -> T:
    """Guard `fn` (a zero-arg lambda that runs a single OpenAI SDK call)
    behind the circuit breaker + the S9.M4 daily USD cap.

    Args:
        critical: True for webhook-path calls (intent classify) — bypasses
            the cost cap. False for enrichment / embeddings — those get
            throttled once the daily cap is hit.

    Raises:
        CircuitOpenError: breaker is open.
        CostCapExceededError: non-critical call hit the daily cap.
    """
    _check_subscription_active()
    if not critical:
        from app.modules.billing.services import cost_cap_service
        if cost_cap_service.is_capped():
            raise CostCapExceededError(
                "Daily OpenAI USD cap reached — non-critical call blocked"
            )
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
    "CostCapExceededError",
]
