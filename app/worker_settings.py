"""S7.M1 — ARQ worker entrypoint.

Invoked in the arq-worker container as:

    arq app.worker_settings.WorkerSettings

`WorkerSettings.functions` is the task registry — every coroutine here
must be enqueued by name from the API side via `arq_queue.get_arq_pool()`.
"""
from __future__ import annotations

import logging

from app.integrations.arq_queue import get_redis_settings
from app.modules.catalog.services.enrichment_worker import (
    enrich_upload_task,
    enrich_bulk_task,
)
from app.modules.catalog.services.csv_import_worker import import_csv_rows_task
from app.modules.bot.services.webhook_worker import process_webhook_event_task

logger = logging.getLogger(__name__)


async def on_startup(ctx: dict) -> None:
    logger.info("[ARQ:worker] startup — functions=%s",
                [f.__name__ for f in WorkerSettings.functions])


async def on_shutdown(ctx: dict) -> None:
    logger.info("[ARQ:worker] shutdown")


class WorkerSettings:
    functions = [
        enrich_upload_task,
        enrich_bulk_task,
        import_csv_rows_task,
        process_webhook_event_task,
    ]

    redis_settings = get_redis_settings()

    # A single approve can spawn a long-running enrichment (many LLM +
    # embedding calls). Give jobs generous headroom; the orchestrator has
    # its own per-item timeouts.
    # 500 products × ~4s each ≈ 35 min; 2 h covers large bulk uploads safely.
    max_jobs = 4              # page-level parallelism: up to 4 pages enriching simultaneously
    job_timeout = 60 * 120    # 2 hours per job
    keep_result = 60 * 60     # keep job result 1h for debugging
    max_tries = 3             # ARQ handles retries with backoff

    on_startup = on_startup
    on_shutdown = on_shutdown
