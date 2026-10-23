"""Batch enrichment orchestrator.

Each ARQ job calls enrich_batch() / enrich_multiple_batches().
Products within a batch are enriched in parallel using asyncio.to_thread so
the sync OpenAI calls don't block the event loop. Every thread — enrichment
itself and the job-tracker status writes around it — opens its own DB
session; a Session is never shared across the concurrently-gathered
coroutines, since concurrent access to one Session is unsafe even under
cooperative scheduling.

Rate limiting (LLM + embed) is enforced inside enrich_product() via the
Redis sliding-window limiter, so it is always shared across all workers and
all concurrent jobs regardless of how many containers are running.

Concurrency per job is controlled by JobQueueManager (default 20).
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import List, Optional

from sqlalchemy.orm import Session

from app import models
from app.constants import ReviewStatus, FailedProductErrorType
from app.core.database import SessionLocal
from app.modules.catalog.repositories import failed_product_repo
from app.modules.catalog.services import job_tracker_service
from app.modules.catalog.services.job_queue_manager import JobQueueManager
from app.modules.catalog.services.product_upload_enrichment import enrich_product

logger = logging.getLogger(__name__)


# ── Thread-pool helper ────────────────────────────────────────────────────────

def _enrich_in_thread(product_id: uuid.UUID, job_id: uuid.UUID) -> Optional[models.Product]:
    """Runs in a thread-pool worker.  Creates its own DB session so SQLAlchemy
    sessions are never shared across threads."""
    db = SessionLocal()
    try:
        return enrich_product(db, product_id, job_id=job_id)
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


def _mark_failed_isolated(upload: models.Product, job_id: uuid.UUID, reason: str) -> None:
    """All-retries-exhausted cleanup for one product, on its own session —
    same concurrent-session hazard as _update_item_status_isolated above,
    since this also runs from within a gathered coroutine."""
    db = SessionLocal()
    try:
        try:
            product = db.query(models.Product).filter(
                models.Product.id == upload.id
            ).first()
            if product and product.review_status == ReviewStatus.PROCESSING:
                product.review_status = ReviewStatus.FAILED
                db.commit()
        except Exception:
            pass

        try:
            failed_product_repo.create(
                db,
                page_id=upload.page_id,
                upload_id=upload.id,
                product_name=upload.product_name,
                category=upload.category,
                stage="enrichment",
                reason=reason,
                error_type=FailedProductErrorType.TRANSIENT,
            )
        except Exception:
            pass

        job_tracker_service.update_item_status(
            db, job_id, str(upload.id),
            "failed", f"❌ {reason}",
        )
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
        logger.info("[BATCH] batch=%d starting — %d products", batch_index, len(batch))

        tasks = [
            self._enrich_with_retry(p, job_id, batch_index, max_retries)
            for p in batch
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        stats = {"completed": 0, "failed": 0}
        for product, result in zip(batch, results):
            if isinstance(result, Exception):
                logger.error("[BATCH] unexpected error for %s: %s", product.id, result)
                stats["failed"] += 1
            elif result:
                stats["completed"] += 1
            else:
                stats["failed"] += 1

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
        upload: models.Product,
        job_id: uuid.UUID,
        batch_index: int,
        max_retries: int,
    ) -> bool:

        for attempt in range(max_retries + 1):
            await self.queue_manager.acquire_enrichment_slot()
            try:
                await asyncio.to_thread(
                    _update_item_status_isolated, job_id, str(upload.id),
                    "processing", "⏳ Enriching…",
                )

                # Run sync enrichment in a thread so the event loop stays free
                product = await asyncio.to_thread(_enrich_in_thread, upload.id, job_id)

                if product:
                    await asyncio.to_thread(
                        _update_item_status_isolated, job_id, str(upload.id),
                        "completed", "✅ Live & Published!",
                    )
                    logger.info("[ENRICH] ✅ %s — enriched", upload.product_name)
                    return True

                # enrich_product returned None — transient failure
                raise RuntimeError("enrich_product returned None")

            except Exception as exc:
                logger.warning(
                    "[ENRICH] attempt %d/%d failed for %s: %s",
                    attempt + 1, max_retries + 1, upload.product_name, exc,
                )
                if attempt < max_retries:
                    wait = 2 ** (attempt + 1)
                    logger.info("[ENRICH] retrying in %ds…", wait)
                    await asyncio.sleep(wait)
                    continue

                # All retries exhausted
                await asyncio.to_thread(
                    _mark_failed_isolated, upload, job_id, f"Failed after {max_retries} retries",
                )
                return False

            finally:
                self.queue_manager.release_enrichment_slot()

        return False  # unreachable but satisfies type checker


def get_orchestrator(db: Session) -> BatchEnrichmentOrchestrator:
    return BatchEnrichmentOrchestrator(db)
