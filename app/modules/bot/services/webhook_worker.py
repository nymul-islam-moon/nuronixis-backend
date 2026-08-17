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


async def process_webhook_event_task(ctx: dict, event: dict, page_id: str) -> dict:
    """Thin wrapper — messenger opens its own SessionLocal, so the task
    body is just the call plus a log line for the worker journal."""
    logger.info("[S9.M2] processing webhook event page=%s sender=%s",
                page_id, (event.get("sender") or {}).get("id"))
    await process_messaging_event(event, page_id)
    return {"ok": True, "page_id": page_id}
