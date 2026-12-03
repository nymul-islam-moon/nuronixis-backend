"""Batch enrichment orchestrator.

Each ARQ job calls enrich_batch() / enrich_multiple_batches().
The unit of work is a PRODUCT: a batch's rows are grouped by product (group_key), and each product is enriched
once for all its variant rows (product_upload_enrichment.enrich_group).
Products within a batch are enriched in parallel using asyncio.to_thread so
the sync OpenAI calls don't block the event loop. Every thread — enrichment
itself and the job-tracker status writes around it — opens its own DB
session; a Session is never shared across the concurrently-gathered
coroutines, since concurrent access to one Session is unsafe even under
cooperative scheduling.

Rate limiting (LLM + embed) is enforced inside enrich_group() via the
Redis sliding-window limiter, so it is always shared across all workers and
all concurrent jobs regardless of how many containers are running.

Concurrency per job is controlled by JobQueueManager (default 20).
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import List

from sqlalchemy.orm import Session

from app import models
from app.core.database import SessionLocal
from app.modules.catalog.services import job_tracker_service
from app.modules.catalog.services.job_queue_manager import JobQueueManager
from app.modules.catalog.services.product_upload_enrichment import enrich_group, record_failure

logger = logging.getLogger(__name__)


# ── Thread-pool helper ────────────────────────────────────────────────────────

def group_products(products: List[models.Product]) -> List[List[models.Product]]:
    """Rows of the same product (page + group_key) together, in first-seen order; a row without a group is
    its own product."""
    groups: dict[tuple, List[models.Product]] = {}
    for p in products:
        groups.setdefault((p.page_id, p.group_key or str(p.id)), []).append(p)
    return list(groups.values())


def _enrich_in_thread(product_ids: List[uuid.UUID], job_id: uuid.UUID) -> int:
    """Runs in a thread-pool worker with its own DB session. Returns how many rows went live.
    Failed rows stay 'processing' so the retry loop can try again (see _mark_failed_isolated)."""
    db = SessionLocal()
    try:
        return len(enrich_group(db, product_ids, job_id=job_id, mark_failed=False))
    finally:
        db.close()


def _update_item_status_isolated(job_id: uuid.UUID, upload_id: str, status: str, message: str = "") -> None:
    """Job-tracker writes for one product's progress, on their own session.

    enrich_batch() runs up to JobQueueManager's concurrency limit (default
    20) of _enrich_with_retry coroutines via asyncio.gather — a shared
    SQLAlchemy Session is not safe for that (update_item_status does a
    read-modify-write on job.items_progress, so two interleaved coroutines
    on the same session can lose one another's update). Each call gets a
    fresh session instead, same isolation as _enrich_in_thread above."""
    db = SessionLocal()
    try:
        job_tracker_service.update_item_status(db, job_id, upload_id, status, message)
    finally:
        db.close()


def _mark_failed_isolated(group: List[models.Product], job_id: uuid.UUID, reason: str) -> None:
    """All retries spent for one product: mark its rows failed and log them, on a session of its own
    (this runs from within a gathered coroutine)."""
    db = SessionLocal()
    try:
        record_failure(db, group[0].page_id, [(p.id, p.product_name, p.category) for p in group],
                       f"❌ {reason}", job_id)
    finally:
        db.close()


# ── Orchestrator ──────────────────────────────────────────────────────────────

class BatchEnrichmentOrchestrator:

    def __init__(self, db: Session) -> None:
        # db is used only for job-tracker updates (always in the async context).
        self.db = db
        self.queue_manager = JobQueueManager()

    # ── Public entry-points ────────────────────────────────────────────────────

    async def enrich_batch(
        self,
        batch: List[models.Product],
        job_id: uuid.UUID,
        batch_index: int = 0,
        max_retries: int = 3,
    ) -> dict:
        groups = group_products(batch)
        logger.info("[BATCH] batch=%d starting — %d rows in %d products", batch_index, len(batch), len(groups))

        tasks = [
            self._enrich_with_retry(g, job_id, batch_index, max_retries)
            for g in groups
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        stats = {"completed": 0, "failed": 0}
        for group, result in zip(groups, results):
            if isinstance(result, Exception):
                logger.error("[BATCH] unexpected error for %s: %s", group[0].id, result)
                stats["failed"] += len(group)
            else:
                stats["completed"] += result
                stats["failed"] += len(group) - result

        logger.info(
            "[BATCH] batch=%d done — %d ok, %d failed",
            batch_index, stats["completed"], stats["failed"],
        )
        return stats

    async def enrich_multiple_batches(
        self,
        batches: List[List[models.Product]],
        job_id: uuid.UUID,
        max_retries: int = 3,
    ) -> dict:
        logger.info("[BATCH] starting %d batches", len(batches))
        overall = {"total": 0, "completed": 0, "failed": 0}

        for idx, batch in enumerate(batches):
            stats = await self.enrich_batch(batch, job_id, idx, max_retries)
            overall["total"]     += len(batch)
            overall["completed"] += stats["completed"]
            overall["failed"]    += stats["failed"]

        logger.info(
            "[BATCH] all batches done — %d/%d succeeded",
            overall["completed"], overall["total"],
        )
        return overall

    # ── Per-product retry loop ─────────────────────────────────────────────────

    async def _enrich_with_retry(
        self,
        group: List[models.Product],
        job_id: uuid.UUID,
        batch_index: int,
        max_retries: int,
    ) -> int:
        """Enrich one product (all its rows in this batch) with retries. Returns how many rows went live."""
        ids = [p.id for p in group]
        label = group[0].base_name or group[0].product_name

        async def status(state: str, message: str) -> None:
            for pid in ids:
                await asyncio.to_thread(_update_item_status_isolated, job_id, str(pid), state, message)

        for attempt in range(max_retries + 1):
            await self.queue_manager.acquire_enrichment_slot()
            try:
                await status("processing", "⏳ Enriching…")
                done = await asyncio.to_thread(_enrich_in_thread, ids, job_id)
                if done:
                    await status("completed", "✅ Live & Published!")
                    logger.info("[ENRICH] ✅ %s — enriched once for %d row(s)", label, done)
                    return done
                raise RuntimeError("enrichment made no row live")

            except Exception as exc:
                logger.warning(
                    "[ENRICH] attempt %d/%d failed for %s: %s",
                    attempt + 1, max_retries + 1, label, exc,
                )
                if attempt < max_retries:
                    wait = 2 ** (attempt + 1)
                    logger.info("[ENRICH] retrying in %ds…", wait)
                    await asyncio.sleep(wait)
                    continue

                await asyncio.to_thread(
                    _mark_failed_isolated, group, job_id, f"Failed after {max_retries} retries",
                )
                return 0

            finally:
                self.queue_manager.release_enrichment_slot()

        return 0  # unreachable but satisfies type checker


def get_orchestrator(db: Session) -> BatchEnrichmentOrchestrator:
    return BatchEnrichmentOrchestrator(db)
