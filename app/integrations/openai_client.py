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
"""
import os
from typing import Callable, TypeVar

from openai import OpenAI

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


def get_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(api_key=os.getenv("OPEN_AI_API_KEY"))
    return _client


def get_client_with_timeout(timeout_s: float = OPENAI_CALL_TIMEOUT_S) -> OpenAI:
    """SDK helper — returns a per-call-timeout view of the shared client."""
    return get_client().with_options(timeout=timeout_s)


def call_openai(fn: Callable[[], T], *, timeout_s: float = OPENAI_CALL_TIMEOUT_S) -> T:
    """Guard `fn` (a zero-arg lambda that runs a single OpenAI SDK call)
    behind the circuit breaker.

    - If the breaker is OPEN → raises `CircuitOpenError` without calling `fn`.
    - Otherwise runs `fn()`; on exception records a failure and re-raises;
      on success records success and returns the SDK response.

    Callers typically pass `lambda: get_client_with_timeout().chat...(...)`
    so both the breaker + per-call timeout are applied together.
    """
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
]
