"""In-request LLM cost tracking — accumulates token usage/cost for the LLM
calls made while handling one webhook message, entirely in memory via a
contextvar. No file I/O; replaces the tracking half of the removed
convo_log.py (messages.jsonl was the other half — a raw diagnostic log that
has been removed).

Used by:
  - orchestrator.py's set_path() calls, tagging the current request with a
    response_path for cost/routing visibility during the request itself.
  - conversation_logger.py's get_llm_summary(), so the per-page opt-in
    conversation log (conversation_log_enabled) can still embed accurate
    per-reply LLM cost without needing a second, always-on log file.
  - message_cost_service.py / product_cost_service.py, which only need the
    PRICING table + _cost() for worst-case cost math — no request context.
"""
from __future__ import annotations

import contextvars
import time
import uuid

_ctx: contextvars.ContextVar = contextvars.ContextVar("llm_cost_event", default=None)

# Rough public list-price USD per 1M tokens (input, output). Update if pricing changes.
PRICING = {
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1": (2.00, 8.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "text-embedding-3-large": (0.13, 0.0),
    "text-embedding-3-small": (0.02, 0.0),
}


def _price(model: str) -> tuple[float, float]:
    key = (model or "").lower()
    if key in PRICING:
        return PRICING[key]
    for name, prices in PRICING.items():
        if key.startswith(name):
            return prices
    return (0.0, 0.0)


def _cost(model: str, prompt_tok: int, completion_tok: int) -> float:
    pin, pout = _price(model)
    return round((prompt_tok / 1_000_000) * pin + (completion_tok / 1_000_000) * pout, 6)


def start_event(customer_id, page_id: str, psid: str, inbound_text, mid: str | None = None) -> None:
    _ctx.set({
        "event_id": uuid.uuid4().hex,
        "customer_id": str(customer_id) if customer_id else None,
        "page_id": page_id,
        "psid": psid,
        "t_start": time.perf_counter(),
        "llm_calls": [],
    })


def record_llm(model: str, prompt_tokens: int, completion_tokens: int = 0, kind: str = "chat") -> None:
    state = _ctx.get()
    if state is None:
        return
    state["llm_calls"].append({
        "model": model,
        "kind": kind,
        "prompt_tokens": int(prompt_tokens or 0),
        "completion_tokens": int(completion_tokens or 0),
        "cost_usd": _cost(model, prompt_tokens or 0, completion_tokens or 0),
    })


def set_path(path: str) -> None:
    """Tag the current event with a response_path (e.g. 'intent:product_search',
    'followup', 'attachment_redirect')."""
    state = _ctx.get()
    if state is not None:
        state["response_path"] = path
    from app.modules.bot.services import tester_context
    tester_context.trace("path", path=path)


def get_llm_summary() -> dict:
    """Return the accumulated LLM usage for the current event without resetting.
    Called by conversation_logger to embed cost data into the per-page JSONL log."""
    state = _ctx.get()
    if state is None:
        return {"used_llm": False, "cost_usd": 0.0, "llm_calls": [], "response_path": None}
    llm_calls = state.get("llm_calls", [])
    return {
        "used_llm": len(llm_calls) > 0,
        "cost_usd": round(sum(c["cost_usd"] for c in llm_calls), 6),
        "llm_calls": llm_calls,
        "response_path": state.get("response_path"),
    }
