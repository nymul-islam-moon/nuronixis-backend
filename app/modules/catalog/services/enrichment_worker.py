"""S7.M1 — ARQ task functions for the async enrichment queue.

These coroutines are executed by the arq worker. Each opens its own DB session,
marks the JobTracker as processing, runs enrichment on Product rows (not the old
ProductUpload staging table), and marks the tracker completed / failed.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any, Iterable

from app.core.database import SessionLocal
from app.integrations.openai_client import (
    NoActiveSubscriptionError,
    subscription_context,
)
from app.modules.catalog.repositories import product_repo
from app.modules.catalog.services import job_tracker_service
from app.modules.catalog.services.batch_enrichment_orchestrator import get_orchestrator
from app.constants import ReviewStatus

logger = logging.getLogger(__name__)

PRODUCTS_PER_BATCH = 20     # matches JobQueueManager's default concurrency


def _to_uuid_list(raw: Iterable[Any]) -> list[uuid.UUID]:
    out = []
    for x in raw:
        out.append(x if isinstance(x, uuid.UUID) else uuid.UUID(str(x)))
    return out


async def enrich_upload_task(ctx: dict, job_id: str, upload_id: str, admin_id: str) -> dict:
    """Approve + enrich a single product. upload_id is actually a product_id.
    Registered as `enrich_upload_task` (name kept for ARQ compatibility).
    """

    job_uuid = uuid.UUID(job_id)
    product_uuid = uuid.UUID(upload_id)
    uuid.UUID(admin_id)                      # rejects a malformed admin id

    logger.info(f"[ARQ:enrich_product] job={job_uuid} product={product_uuid} "
                f"try={ctx.get('job_try', 1)}")

    from app.integrations.arq_queue import mark_page_busy, mark_page_idle
    redis = ctx.get("redis")
    busy_page_id = None  # set once the product row (and its page) is resolved

    db = SessionLocal()
    try:
        job_tracker_service.mark_job_processing(db, job_uuid)

        product = product_repo.get_by_id(db, product_uuid)
        if not product:
            job_tracker_service.update_item_status(db, job_uuid, str(product_uuid),
                                                   "failed", "Product not found")
            job_tracker_service.mark_job_failed(db, job_uuid, "Product not found")
            return {"status": "failed", "reason": "product_not_found"}

        if redis is not None:
            busy_page_id = str(product.page_id)
            await mark_page_busy(redis, busy_page_id)

        try:
            with subscription_context(product.page_id):
                orchestrator = get_orchestrator(db)
                stats = await orchestrator.enrich_batch([product], job_uuid, batch_index=0)
        except NoActiveSubscriptionError as exc:
            logger.warning(f"[ARQ:enrich_product] gated job={job_uuid} err={exc}")
            job_tracker_service.mark_job_failed(db, job_uuid,
                                                f"Subscription inactive: {exc}")
            return {"status": "gated", "reason": "no_active_subscription"}

        logger.info(f"[ARQ:enrich_product] complete job={job_uuid} stats={stats}")

        if stats["failed"] == 0:
            job_tracker_service.mark_job_completed(db, job_uuid)
        else:
            job_tracker_service.mark_job_failed(db, job_uuid, "Enrichment failed")
        return {"status": "done", "stats": stats}

    except Exception as e:
        error_msg = f"{type(e).__name__}: {e}"
        logger.error(f"[ARQ:enrich_product] fatal job={job_uuid} err={error_msg}",
                     exc_info=True)
        try:
            job_tracker_service.mark_job_failed(db, job_uuid, error_msg)
        except Exception:
            pass
        raise
    finally:
        db.close()
        if redis is not None and busy_page_id is not None:
            await mark_page_idle(redis, busy_page_id)


async def enrich_bulk_task(ctx: dict, upload_ids: list[str],
                           job_id: str, admin_id: str) -> dict:
    """Approve + enrich a batch of products. upload_ids are product_ids.
    Registered as `enrich_bulk_task` (name kept for ARQ compatibility).
    """

    job_uuid = uuid.UUID(job_id)
    product_uuids = _to_uuid_list(upload_ids)
    uuid.UUID(admin_id)                      # rejects a malformed admin id

    logger.info(f"[ARQ:enrich_bulk] job={job_uuid} count={len(product_uuids)} "
                f"try={ctx.get('job_try', 1)}")

    from app.integrations.arq_queue import mark_page_busy, mark_page_idle
    redis = ctx.get("redis")
    busy_page_id = None  # set once the first product (and its page) is resolved

    db = SessionLocal()
    try:
        job_tracker_service.mark_job_processing(db, job_uuid)

        products = [
            product_repo.get_by_id(db, uid)
            for uid in product_uuids
        ]
        products = [p for p in products if p]
        if not products:
            job_tracker_service.mark_job_failed(db, job_uuid, "No valid products found")
            return {"status": "failed", "reason": "no_valid_products"}

        invalid = [p for p in products if p.review_status not in (ReviewStatus.SUBMITTED, ReviewStatus.PROCESSING)]
        if invalid:
            reason = f"{len(invalid)} products not in enrichable status"
            logger.warning(f"[ARQ:enrich_bulk] {reason}")
            for p in invalid:
                job_tracker_service.update_item_status(db, job_uuid, str(p.id),
                                                       "failed", reason)
            products = [p for p in products if p not in invalid]

        if not products:
            job_tracker_service.mark_job_failed(db, job_uuid, "No products in requested status")
            return {"status": "failed", "reason": "no_requested_products"}

        # One LLM call per PRODUCT, so a product's variant rows must stay in one batch.
        from app.modules.catalog.services.batch_enrichment_orchestrator import group_products
        groups = group_products(products)
        batches = [[p for g in groups[i:i + PRODUCTS_PER_BATCH] for p in g]
                   for i in range(0, len(groups), PRODUCTS_PER_BATCH)]
        logger.info(f"[ARQ:enrich_bulk] {len(products)} rows, {len(groups)} products, "
                    f"{len(batches)} batches for job={job_uuid}")

        # Attribution note: a bulk job is usually one page's products (the
        # router's own comment says as much), so the busy counter — like
        # subscription_context below it — is charged to the first
        # product's page even in the rare mixed-page case.
        page_id = products[0].page_id
        if redis is not None:
            busy_page_id = str(page_id)
            await mark_page_busy(redis, busy_page_id)
        try:
            with subscription_context(page_id):
                orchestrator = get_orchestrator(db)
                stats = await orchestrator.enrich_multiple_batches(batches, job_uuid,
                                                                    max_retries=3)
        except NoActiveSubscriptionError as exc:
            logger.warning(f"[ARQ:enrich_bulk] gated job={job_uuid} err={exc}")
            job_tracker_service.mark_job_failed(db, job_uuid,
                                                f"Subscription inactive: {exc}")
            return {"status": "gated", "reason": "no_active_subscription"}

        logger.info(f"[ARQ:enrich_bulk] complete job={job_uuid} stats={stats}")

        job_tracker_service.mark_job_completed(db, job_uuid)
        return {"status": "done", "stats": stats}

    except Exception as e:
        error_msg = f"{type(e).__name__}: {e}"
        logger.error(f"[ARQ:enrich_bulk] fatal job={job_uuid} err={error_msg}",
                     exc_info=True)
        try:
            job_tracker_service.mark_job_failed(db, job_uuid, error_msg)
        except Exception:
            pass
        raise
    finally:
        db.close()
        if redis is not None and busy_page_id is not None:
            await mark_page_idle(redis, busy_page_id)
