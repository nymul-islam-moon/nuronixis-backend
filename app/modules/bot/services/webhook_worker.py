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


async def process_webhook_event_task(ctx: dict, event: dict, page_id: str,
                                     event_row_id: str | None = None) -> dict:
    """Thin wrapper — messenger opens its own SessionLocal, so the task
    body is just the call plus a log line for the worker journal.

    `page_id` here is Meta's page id, not our internal Page.id — resolve
    it once for the per-page worker-busy counter (Page Details worker
    panel), which is keyed by our own UUID everywhere else in the app."""
    logger.info("[S9.M2] processing webhook event page=%s sender=%s",
                page_id, (event.get("sender") or {}).get("id"))

    internal_page_id = await _resolve_internal_page_id(page_id)

    from app.integrations.arq_queue import mark_page_busy, mark_page_idle
    redis = ctx.get("redis")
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
