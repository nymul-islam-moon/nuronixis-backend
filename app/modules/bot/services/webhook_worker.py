"""S9.M2 — ARQ task that runs the messenger pipeline out-of-process.

The webhook handler (`webhook.py`) enqueues one job per messaging event
so `POST /webhook` can return 200 in < 500 ms and Meta doesn't retry.
The heavy lifting (intent cascade, LLM calls, DB writes, Send API)
happens in the arq-worker container.

Registered in `app/worker_settings.py::WorkerSettings.functions`.
"""
from __future__ import annotations

import logging
import time
import uuid

from app.core import log_portal
from app.modules.bot.services import combiner
from app.modules.bot.services.messenger import process_messaging_event
from app.modules.bot.services.messenger.send import send_typing_indicator

logger = logging.getLogger(__name__)

# S3 — retry budget while waiting for the per-customer lock. With the
# growing delay (0.25 s, 0.5 s, ... capped at 2 s) this waits ~70 s; after
# that the message is re-queued as a new job, never processed unlocked.
CONVERSATION_MAX_TRIES = 40


async def process_webhook_event_task(ctx: dict, event: dict, page_id: str,
                                     event_row_id: str | None = None) -> dict:
    """Thin wrapper — messenger opens its own SessionLocal, so the task
    body is just the call plus a log line for the worker journal.

    `page_id` here is Meta's page id, not our internal Page.id — resolve
    it once for the per-page worker-busy counter (Page Details worker
    panel), which is keyed by our own UUID everywhere else in the app."""
    psid = (event.get("sender") or {}).get("id")
    logger.info("[S9.M2] processing webhook event page=%s sender=%s", page_id, psid)

    from app.integrations.arq_queue import (
        Retry, acquire_conversation_lock, mark_page_busy, mark_page_idle,
        release_conversation_lock,
    )
    redis = ctx.get("redis")

    # Quick free-text messages wait for their neighbours and are answered once
    # (AI engine only). The flush job below sends them back as one event.
    if redis is not None and await combiner.try_buffer(
            redis, event, page_id, typing=send_typing_indicator):
        await _close_audit_row(event_row_id, page_id, psid, "processed", None)
        return {"ok": True, "page_id": page_id, "buffered": True}

    # S3 — one message per customer at a time. If this customer's previous
    # message is still being handled, put this job back on the queue with a
    # short, growing delay instead of running both in parallel.
    lock_token = None
    if redis is not None and psid:
        lock_token = await acquire_conversation_lock(redis, page_id, psid)
        if lock_token is None:
            job_try = ctx.get("job_try", 1)
            if job_try < CONVERSATION_MAX_TRIES:
                raise Retry(defer=min(0.25 * job_try, 2.0))
            # Retry budget used up: queue a fresh job (new try counter) rather
            # than ever running without the lock. The lock's TTL guarantees it
            # frees up eventually, so the message is neither dropped nor raced.
            logger.warning("[S3] conversation still busy after %d tries, re-queueing page=%s sender=%s",
                           job_try, page_id, psid)
            await redis.enqueue_job("process_webhook_event_task", event, page_id, event_row_id,
                                    _defer_by=2.0)
            return {"ok": True, "page_id": page_id, "requeued": True}

    internal_page_id = await _resolve_internal_page_id(page_id)

    # N50 — one trace id per message: stamped on every log line written while
    # it runs and on the page's message log entries, so a wrong reply can be
    # followed step by step in the System Monitor. The step summary below is
    # always logged, even when the page's message logging is off (no text).
    message = event.get("message") or event.get("postback") or {}
    mid = str(message.get("mid") or "")
    trace = "m-" + (mid[-10:] if mid else uuid.uuid4().hex[:10])
    trace_token = log_portal.request_id_var.set(trace)
    mid_token = log_portal.message_id_var.set(mid or None)
    kind = "postback" if event.get("postback") else "message"
    started = time.perf_counter()
    logger.info("[TRACE] received %s page=%s psid=%s", kind, internal_page_id or page_id, psid)

    if redis is not None and internal_page_id:
        await mark_page_busy(redis, internal_page_id)
    try:
        await process_messaging_event(event, page_id)
    except Exception as exc:
        logger.warning("[TRACE] failed after %d ms: %s", (time.perf_counter() - started) * 1000,
                     type(exc).__name__)
        await _close_audit_row(event_row_id, page_id, psid, "failed", str(exc)[:500])
        raise
    else:
        logger.info("[TRACE] done in %d ms", (time.perf_counter() - started) * 1000)
        await _close_audit_row(event_row_id, page_id, psid, "processed", None)
    finally:
        log_portal.request_id_var.reset(trace_token)
        log_portal.message_id_var.reset(mid_token)
        if redis is not None and internal_page_id:
            await mark_page_idle(redis, internal_page_id)
        if lock_token is not None:
            await release_conversation_lock(redis, page_id, psid, lock_token)

    return {"ok": True, "page_id": page_id}


async def flush_combined_messages_task(ctx: dict, page_id: str, psid: str) -> dict:
    """Answer a customer's buffered messages together once they stop typing."""
    from app.integrations.arq_queue import Retry

    redis = ctx["redis"]
    messages, wait = await combiner.take_ready(redis, page_id, psid)
    if wait > 0:
        raise Retry(defer=wait)
    if not messages:
        return {"ok": True, "empty": True}
    await redis.enqueue_job("process_webhook_event_task", combiner.combined_event(psid, messages), page_id, None)
    return {"ok": True, "messages": len(messages)}


async def _resolve_internal_page_id(meta_page_id: str) -> str | None:
    """Meta page id -> our Page.id (UUID string), or None if unregistered.
    Uses the cached PageRef (S6a), the same snapshot send.py reads, so the
    lookup is shared instead of repeated per message."""
    import asyncio
    from app.modules.pages.services import page_service

    ref = await asyncio.to_thread(page_service.get_page_ref_by_meta_id, meta_page_id)
    return str(ref.id) if ref else None


async def _close_audit_row(event_row_id: str | None, page_id: str, psid: str | None,
                           status: str, error: str | None) -> None:
    """Save the message's webhook record, once, with its final status. The record is not written when the
    message arrives (the id only travels with the job); an older row left open at deploy time is updated.
    Combined messages carry no row id; nothing to do then."""
    if not event_row_id:
        return
    import asyncio
    from app.modules.bot.services.webhook_service import close_webhook_events
    try:
        await asyncio.to_thread(close_webhook_events, [(event_row_id, page_id, psid, status, error)])
    except Exception as exc:  # noqa: BLE001
        logger.warning("[S7] could not save webhook event %s: %s", event_row_id, exc)
