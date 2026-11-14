"""Brings every connected Page's webhook subscription up to date.

A Page connected before a webhook field was added (message_echoes) only receives the fields it was
subscribed with, so once per field list each connected Page is subscribed again. Run by the worker at
start; a Redis marker per Page and field list keeps later starts from repeating it."""
from __future__ import annotations

import logging

from app.core.database import SessionLocal
from app.integrations import chat_memory, meta_graph
from app.modules.pages.repositories import page_repo

logger = logging.getLogger(__name__)

_MARKER = "webhook_fields:v2:"     # bump with the field list in meta_graph.subscribe_page_to_webhook


def resubscribe_connected_pages() -> dict:
    """Returns {"done": n, "skipped": n, "failed": n}. Never raises."""
    result = {"done": 0, "skipped": 0, "failed": 0}
    try:
        db = SessionLocal()
        try:
            pages = [(p.meta_page_id, p.meta_page_access_token) for p in page_repo.list_meta_connected(db)
                     if p.meta_page_id and p.meta_page_access_token]
        finally:
            db.close()
        r = chat_memory.client()
        for meta_page_id, token in pages:
            key = f"{_MARKER}{meta_page_id}"
            if r.exists(key):
                result["skipped"] += 1
                continue
            ok, note = meta_graph.subscribe_page_to_webhook(meta_page_id, token)
            if ok:
                r.set(key, "1")
                result["done"] += 1
            else:
                result["failed"] += 1
                logger.warning("[WEBHOOK SUBSCRIBE] page=%s failed: %s", meta_page_id, note)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[WEBHOOK SUBSCRIBE] could not run: %s", type(exc).__name__)
    logger.info("[WEBHOOK SUBSCRIBE] connected pages re-subscribed for message echoes: %s", result)
    return result
