"""Dry-run context for the Bot Tester.

While a run is active (set per asyncio task via a ContextVar, so concurrent
real webhook events are never affected):
  - send_text_message captures the reply instead of calling Meta;
  - the orchestrator resolves the page by its internal id and skips the Meta /
    subscription gates;
  - anything that would write real customer data (orders, stock requests,
    conversation-log files) is skipped;
  - key steps add entries to a trace the caller returns.

Test customers use a psid that starts with TEST_PSID_PREFIX so their data can
be found and purged.
"""
from __future__ import annotations

import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field

TEST_PSID_PREFIX = "test-"
_MAX_TRACE_VALUE_CHARS = 300


@dataclass
class TesterRun:
    page_id: uuid.UUID
    psid: str
    replies: list[str] = field(default_factory=list)
    trace: list[dict] = field(default_factory=list)
    engine: str | None = None   # "ai" | "classic": overrides settings.BOT_ENGINE for this run


_run: ContextVar[TesterRun | None] = ContextVar("tester_run", default=None)


def new_psid(conversation_id: str | None = None) -> str:
    """A test customer id; the same conversation_id always maps to the same psid."""
    cid = "".join(c for c in (conversation_id or uuid.uuid4().hex[:12]) if c.isalnum() or c in "-_")[:40]
    return TEST_PSID_PREFIX + (cid or uuid.uuid4().hex[:12])


def page_key(page_id: uuid.UUID) -> str:
    """The page_id string the runner passes to the pipeline for a page that may
    have no Meta id."""
    return f"tester:{page_id}"


def is_test_psid(psid: str | None) -> bool:
    return bool(psid) and psid.startswith(TEST_PSID_PREFIX)


def start(page_id: uuid.UUID, psid: str, engine: str | None = None):
    """Begin a dry run in the current context. Returns the token for stop()."""
    if not is_test_psid(psid):
        raise ValueError("a tester run needs a test- psid")
    return _run.set(TesterRun(page_id=page_id, psid=psid, engine=engine))


def stop(token) -> TesterRun | None:
    run = _run.get()
    _run.reset(token)
    return run


def active() -> bool:
    return _run.get() is not None


def current() -> TesterRun | None:
    return _run.get()


def capture_reply(text: str) -> None:
    run = _run.get()
    if run is not None:
        run.replies.append(text)


def trace(step: str, **data) -> None:
    """Record one step. No-op outside a dry run, so callers never need to check."""
    run = _run.get()
    if run is None:
        return
    clean = {}
    for k, v in data.items():
        if isinstance(v, str) and len(v) > _MAX_TRACE_VALUE_CHARS:
            v = v[:_MAX_TRACE_VALUE_CHARS] + "…"
        clean[k] = v
    run.trace.append({"step": step, **clean})
