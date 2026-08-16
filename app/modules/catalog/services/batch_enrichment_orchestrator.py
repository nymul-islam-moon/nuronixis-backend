"""
Batch enrichment orchestrator - handles bulk product enrichment with:
- Intelligent batching (token-aware)
- Error classification and recovery
- Real cost tracking
- Job progress updates
- Concurrency + rate limiting
- Circuit breaker integration
"""
import asyncio
import logging
import uuid
from datetime import datetime
from typing import List, Optional, Tuple
from decimal import Decimal

from sqlalchemy.orm import Session
from app import models
from app.modules.catalog.repositories import product_upload_repo, failed_product_repo
from app.modules.catalog.services import job_tracker_service
from app.modules.catalog.services.cost_calculator import calculate_actual_costs, get_cost_breakdown
from app.modules.catalog.services.error_classifier import ErrorType, ErrorStage, classify_error, get_error_details
from app.modules.catalog.services.job_queue_manager import JobQueueManager
from app.modules.catalog.services.product_upload_enrichment import enrich_product_upload

logger = logging.getLogger(__name__)


class BatchEnrichmentOrchestrator:
    """
    Orchestrates batch enrichment of multiple products with:
    - Concurrency control
    - Rate limiting
    - Error recovery
    - Progress tracking
    """

    def __init__(self, db: Session):
        self.db = db
        self.queue_manager = JobQueueManager()  # fresh per-job — avoids shared asyncio.Lock across event loops
        self.stats = {
            "total": 0,
            "completed": 0,
            "failed": 0,
            "retried": 0,
        }

    async def enrich_batch(
        self,
        batch: List[models.ProductUpload],
        job_id: uuid.UUID,
        batch_index: int = 0,
        max_retries: int = 3
    ) -> dict:
        """
        Enrich a single batch of products with concurrency + rate limiting.

        Args:
            batch: List of ProductUpload objects to enrich
            job_id: JobTracker ID for progress updates
            batch_index: Index of this batch (for logging)
            max_retries: Max retries per product

        Returns:
            Stats dict: {completed, failed, retried}
        """
        logger.info(f"[BATCH_ENRICHMENT] Batch {batch_index}: starting with {len(batch)} products")

        batch_stats = {"completed": 0, "failed": 0, "retried": 0}

        # Process each product in the batch with concurrency control
        tasks = []
        for upload in batch:
            task = self._enrich_product_with_retry(
                upload,
                job_id,
                batch_index,
                max_retries
            )
            tasks.append(task)

        # Run all tasks concurrently (but concurrency limiter will throttle)
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Process results
        for upload, result in zip(batch, results):
            if isinstance(result, Exception):
                logger.error(f"[BATCH_ENRICHMENT] Unexpected error for {upload.id}: {result}")
                batch_stats["failed"] += 1
            elif result is True:
                batch_stats["completed"] += 1
            else:
                batch_stats["failed"] += 1

        logger.info(
            f"[BATCH_ENRICHMENT] Batch {batch_index} complete: "
            f"{batch_stats['completed']} ok, {batch_stats['failed']} failed"
        )

        return batch_stats

    async def _enrich_product_with_retry(
        self,
        upload: models.ProductUpload,
        job_id: uuid.UUID,
        batch_index: int,
        max_retries: int
    ) -> bool:
        """
        Enrich a single product with retry logic.

        Returns:
            True if successful, False otherwise
        """
        retry_count = 0

        while retry_count <= max_retries:
            try:
                # Acquire concurrency slot
                await self.queue_manager.acquire_enrichment_slot()
                logger.debug(f"[ENRICH] Acquired slot for {upload.product_name}")

                try:
                    # Update progress: processing
                    job_tracker_service.update_item_status(
                        self.db,
                        job_id,
                        str(upload.id),
                        "processing",
                        "⏳ LLM normalization..."
                    )

                    # CALL ENRICHMENT (this calls LLM + embeddings)
                    product = await self._enrich_with_cost_tracking(upload, job_id)

                    if product:
                        # Success
                        job_tracker_service.update_item_status(
                            self.db,
                            job_id,
                            str(upload.id),
                            "completed",
                            "✅ Live & Published!"
                        )
                        logger.info(f"[ENRICH] ✅ {upload.product_name}: enriched successfully")
                        return True
                    else:
                        # Enrichment returned None
                        raise Exception("Enrichment returned no product")

                except Exception as e:
                    error_msg = str(e)
                    error_type_str = type(e).__name__

                    # Classify the error
                    error_type, user_msg = classify_error(e, ErrorStage.ENRICHMENT)

                    logger.warning(
                        f"[ENRICH] Attempt {retry_count + 1}/{max_retries + 1} failed: "
                        f"{error_type_str}: {error_msg}"
                    )

                    # Decide: retry, permanent, or system?
                    if error_type == ErrorType.TRANSIENT and retry_count < max_retries:
                        # Retry with exponential backoff
                        wait_time = 2 ** (retry_count + 1)
                        logger.info(f"[ENRICH] Retrying in {wait_time}s...")
                        await asyncio.sleep(wait_time)
                        retry_count += 1
                        continue

                    elif error_type == ErrorType.TRANSIENT:
                        # TRANSIENT but retries exhausted — break to max-retries-exhausted block
                        logger.warning(f"[ENRICH] {upload.product_name}: transient error, retries exhausted")
                        break

                    elif error_type == ErrorType.PERMANENT:
                        # Create FailedProduct record
                        failed_product_repo.create(
                            self.db,
                            page_id=upload.page_id,
                            upload_id=upload.id,
                            product_name=upload.product_name,
                            category=upload.category,
                            stage="enrichment",
                            reason=user_msg,
                            error_type="permanent",
                            error_details=get_error_details(e),
                        )

                        # Auto-reject the upload
                        upload.submission_status = "rejected"
                        upload.approval_status = "rejected"
                        upload.rejection_reason = f"⚠️ {user_msg}"
                        upload.rejected_at = datetime.utcnow()
                        self.db.commit()

                        job_tracker_service.update_item_status(
                            self.db,
                            job_id,
                            str(upload.id),
                            "failed",
                            f"❌ {user_msg}"
                        )

                        logger.warning(f"[ENRICH] ❌ {upload.product_name}: permanent error, auto-rejected")
                        return False

                    elif error_type == ErrorType.SYSTEM:
                        # System error - log and raise to halt all processing
                        logger.error(f"[ENRICH] 🚨 SYSTEM ERROR: {user_msg}")
                        job_tracker_service.mark_job_failed(self.db, job_id, f"System error: {user_msg}")
                        raise  # Re-raise to halt

                finally:
                    # Always release the concurrency slot
                    self.queue_manager.release_enrichment_slot()

            except Exception as e:
                logger.error(f"[ENRICH] Fatal error: {e}", exc_info=True)
                raise

        # Max retries exhausted
        logger.error(f"[ENRICH] ❌ {upload.product_name}: max retries exhausted")
        failed_product_repo.create(
            self.db,
            page_id=upload.page_id,
            upload_id=upload.id,
            product_name=upload.product_name,
            category=upload.category,
            stage="enrichment",
            reason=f"Failed after {max_retries} retries",
            error_type="transient",
        )
        job_tracker_service.update_item_status(
            self.db,
            job_id,
            str(upload.id),
            "failed",
            f"Failed after {max_retries} retries"
        )
        return False

    async def _enrich_with_cost_tracking(
        self,
        upload: models.ProductUpload,
        job_id: uuid.UUID
    ) -> Optional[models.Product]:
        """
        Enrich product and capture actual costs.

        This wraps the existing enrich_product_upload() but captures costs.

        Returns:
            Product object if successful, None otherwise
        """
        from app.modules.catalog.services.product_upload_enrichment import enrich_product_upload

        # Rate limit LLM call
        await self.queue_manager.acquire_llm_quota()

        # Call the enrichment function (synchronous, but we're in async context)
        # This will call LLM and embeddings
        product = enrich_product_upload(self.db, upload.id, job_id=job_id)

        if product:
            # Extract costs from response headers / API responses
            # For now, costs are already tracked by enrich_product_upload()
            # This will be enhanced when we refactor enrich_product_upload

            # Log the actual costs
            logger.info(
                f"[COST] {upload.product_name}: "
                f"${float(upload.actual_cost_usd)} USD, "
                f"৳{float(upload.actual_cost_bdt)} BDT"
            )

            return product

        return None

    async def enrich_multiple_batches(
        self,
        batches: List[List[models.ProductUpload]],
        job_id: uuid.UUID,
        max_retries: int = 3
    ) -> dict:
        """
        Enrich multiple batches sequentially.

        Batches are processed one at a time to avoid overwhelming the system.

        Args:
            batches: List of batches (each batch is a list of ProductUpload)
            job_id: JobTracker ID for progress updates
            max_retries: Max retries per product

        Returns:
            Overall stats: {total, completed, failed, retried}
        """
        logger.info(f"[BATCH_ENRICHMENT] Starting {len(batches)} batches")

        overall_stats = {"total": 0, "completed": 0, "failed": 0}

        for batch_index, batch in enumerate(batches):
            logger.info(f"[BATCH_ENRICHMENT] Processing batch {batch_index + 1}/{len(batches)}")

            batch_stats = await self.enrich_batch(batch, job_id, batch_index, max_retries)

            overall_stats["total"] += len(batch)
            overall_stats["completed"] += batch_stats["completed"]
            overall_stats["failed"] += batch_stats["failed"]

        logger.info(
            f"[BATCH_ENRICHMENT] All {len(batches)} batches complete: "
            f"{overall_stats['completed']}/{overall_stats['total']} succeeded"
        )

        return overall_stats


def get_orchestrator(db: Session) -> BatchEnrichmentOrchestrator:
    """Get a fresh orchestrator instance."""
    return BatchEnrichmentOrchestrator(db)
