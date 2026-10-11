"""S9.M2 — ARQ task that runs the messenger pipeline out-of-process.

The webhook handler (`webhook.py`) enqueues one job per messaging event
so `POST /webhook` can return 200 in < 500 ms and Meta doesn't retry.
The heavy lifting (intent cascade, LLM calls, DB writes, Send API)
happens in the arq-worker container.

Registered in `app/worker_settings.py::WorkerSettings.functions`.
"""
from __future__ import annotations

import logging

from app.modules.bot.services.messenger import process_messaging_event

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

    if redis is not None and internal_page_id:
        await mark_page_busy(redis, internal_page_id)
    try:
        await process_messaging_event(event, page_id)
    except Exception as exc:
        await _close_audit_row(event_row_id, "failed", str(exc)[:500])
        raise
    else:
        await _close_audit_row(event_row_id, "processed", None)
    finally:
        if redis is not None and internal_page_id:
            await mark_page_idle(redis, internal_page_id)
        if lock_token is not None:
            await release_conversation_lock(redis, page_id, psid, lock_token)

    return {"ok": True, "page_id": page_id}


async def _resolve_internal_page_id(meta_page_id: str) -> str | None:
    """Meta page id -> our Page.id (UUID string), or None if unregistered.
    Cheap, single-row lookup — same resolution process_messaging_event
    does internally, done here too since it doesn't return the resolved
    Page and this task shouldn't reach into its internals for one field."""
    from app.core.database import SessionLocal
    from app.modules.pages.services import page_service

    db = SessionLocal()
    try:
        page = page_service.get_page_by_meta_id(db, meta_page_id)
        return str(page.id) if page else None
    finally:
        db.close()


async def _close_audit_row(event_row_id: str | None, status: str, error: str | None) -> None:
    """S7 — mark the webhook_events row created at ingest as finished.
    Jobs queued before this change carry no row id; nothing to do then."""
    if not event_row_id:
        return
    import asyncio
    from app.modules.bot.services.webhook_service import close_webhook_events
    try:
        await asyncio.to_thread(close_webhook_events, [(event_row_id, status, error)])
    except Exception as exc:  # noqa: BLE001
        logger.warning("[S7] could not close webhook event %s: %s", event_row_id, exc)
