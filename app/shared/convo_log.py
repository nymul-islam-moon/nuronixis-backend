"""Conversation log — one JSON object per line at /app/logs/messages.jsonl.

Writes are direct file appends (no Python logging module, no propagation), so
nothing bleeds into `docker logs`. The file lives inside the mounted app dir,
so it also shows up on the host at backend/logs/messages.jsonl.

One "event" = one inbound webhook message. LLM calls made while handling that
event are accumulated in a contextvar and attached to the outbound log line
that closes the event (so cost is grouped per reply).
"""
from __future__ import annotations

import contextvars
import json
import os
import threading
import time
import uuid
from datetime import datetime

LOG_PATH = "/app/logs/messages.jsonl"
os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)

_lock = threading.Lock()
_ctx: contextvars.ContextVar = contextvars.ContextVar("convo_event", default=None)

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


def _write(entry: dict) -> None:
    line = json.dumps(entry, default=str, ensure_ascii=False)
    with _lock:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def start_event(customer_id, page_id: str, psid: str, inbound_text, mid: str | None = None) -> None:
    event_id = uuid.uuid4().hex
    state = {
        "event_id": event_id,
        "customer_id": str(customer_id) if customer_id else None,
        "page_id": page_id,
        "psid": psid,
        "t_start": time.perf_counter(),
        "llm_calls": [],
    }
    _ctx.set(state)
    _write({
        "ts": datetime.utcnow().isoformat() + "Z",
        "event_id": event_id,
        "direction": "in",
        "customer_id": state["customer_id"],
        "page_id": page_id,
        "psid": psid,
        "mid": mid,
        "text": inbound_text,
    })


def record_llm(model: str, prompt_tokens: int, completion_tokens: int = 0, kind: str = "chat") -> None:
    entry = {
        "model": model,
        "kind": kind,
        "prompt_tokens": int(prompt_tokens or 0),
        "completion_tokens": int(completion_tokens or 0),
        "cost_usd": _cost(model, prompt_tokens or 0, completion_tokens or 0),
    }
    state = _ctx.get()
    if state is not None:
        state["llm_calls"].append(entry)
    else:
        _write({
            "ts": datetime.utcnow().isoformat() + "Z",
            "direction": "llm_standalone",
            **entry,
        })


def set_path(path: str) -> None:
    """Tag the current event with a response_path (e.g. 'intent:product_search',
    'followup', 'attachment_redirect'). The outbound log line will carry it."""
    state = _ctx.get()
    if state is not None:
        state["response_path"] = path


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


def record_outbound(text: str, kind: str = "text", response_path: str | None = None, extra: dict | None = None) -> None:
    state = _ctx.get()
    llm_calls = state["llm_calls"] if state else []
    total_prompt = sum(c["prompt_tokens"] for c in llm_calls)
    total_completion = sum(c["completion_tokens"] for c in llm_calls)
    total_cost = round(sum(c["cost_usd"] for c in llm_calls), 6)
    entry = {
        "ts": datetime.utcnow().isoformat() + "Z",
        "event_id": state["event_id"] if state else None,
        "direction": "out",
        "customer_id": state["customer_id"] if state else None,
        "page_id": state["page_id"] if state else None,
        "psid": state["psid"] if state else None,
        "kind": kind,
        "text": text,
        "response_path": response_path or (state.get("response_path") if state else None),
        "used_llm": len(llm_calls) > 0,
        "llm_calls": llm_calls,
        "llm_total_prompt_tokens": total_prompt,
        "llm_total_completion_tokens": total_completion,
        "llm_total_cost_usd": total_cost,
        "latency_ms": int((time.perf_counter() - state["t_start"]) * 1000) if state else None,
    }
    if extra:
        entry["extra"] = extra
    _write(entry)
