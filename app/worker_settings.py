"""S7.M1 — ARQ worker entrypoint.

Invoked in the arq-worker container as:

    arq app.worker_settings.WorkerSettings

`WorkerSettings.functions` is the task registry — every coroutine here
must be enqueued by name from the API side via `arq_queue.get_arq_pool()`.
"""
from __future__ import annotations

import logging

from app.core.settings import settings
from app.integrations.arq_queue import cron, func, get_redis_settings
from app.modules.catalog.services.enrichment_worker import (
    enrich_upload_task,
    enrich_bulk_task,
)
from app.modules.catalog.services.csv_import_worker import import_csv_rows_task
from app.modules.bot.services.webhook_worker import CONVERSATION_MAX_TRIES, process_webhook_event_task
from app.modules.catalog.services.enrichment_reaper import reap_stale_processing_task
from app.modules.bot.services.schedulers import lifecycle_sweep_task, order_cleanup_task
from app.modules.pages.services.meta_compliance_service import meta_data_deletion_task

logger = logging.getLogger(__name__)

# Worker room size — floor(SERVER_CORES * 2 * 0.70), computed once at process
# start from .env (settings.total_workers). This is THE apply step for a
# server-capacity change: ARQ's concurrency can only be set when a worker
# process starts, so there is no live "apply" button anywhere — updating
# SERVER_CORES in .env and restarting this container IS how a new room size
# takes effect. Falls back to the pre-redesign default (4) when
# SERVER_CORES isn't set yet, so an unconfigured server doesn't boot with
# zero workers and silently stop processing everything.
_FALLBACK_MAX_JOBS = 4
_computed_max_jobs = settings.total_workers if settings.server_configured else _FALLBACK_MAX_JOBS

if not settings.server_configured:
    logger.warning(
        "[ARQ:worker] SERVER_CORES not set in .env — falling back to max_jobs=%d. "
        "Set SERVER_CORES (and SERVER_SIZE_GB/SERVER_PRICE_BDT/SERVER_DURATION_DAYS) "
        "for a real, server-sized worker room.",
        _FALLBACK_MAX_JOBS,
    )
else:
    logger.info(
        "[ARQ:worker] room sized from SERVER_CORES=%s -> max_jobs=%d "
        "(floor(cores * 2 * 0.70))",
        settings.SERVER_CORES, _computed_max_jobs,
    )


def _task_name(f) -> str:
    return getattr(f, "name", None) or getattr(f, "__name__", repr(f))


async def on_startup(ctx: dict) -> None:
    logger.info("[ARQ:worker] startup — functions=%s max_jobs=%d",
                [_task_name(f) for f in WorkerSettings.functions], WorkerSettings.max_jobs)


async def on_shutdown(ctx: dict) -> None:
    logger.info("[ARQ:worker] shutdown")


class WorkerSettings:
    functions = [
        enrich_upload_task,
        enrich_bulk_task,
        import_csv_rows_task,
        # S3 — own retry budget: waiting for the per-customer lock uses Retry.
        func(process_webhook_event_task, max_tries=CONVERSATION_MAX_TRIES + 1),
        meta_data_deletion_task,
    ]

    # S8b — every 15 minutes, fail products stuck in `processing` (lost
    # enqueue or dead job) so they reach the admin's failed/retry list.
    cron_jobs = [
        cron(reap_stale_processing_task, minute={0, 15, 30, 45}, run_at_startup=False),
        # S13b — moved here from asyncio loops in every API process, so each
        # sweep runs once per tick across all containers (ARQ cron jobs get
        # a unique id per scheduled time). No run_at_startup: that is NOT
        # de-duplicated, so every worker container would run it.
        cron(order_cleanup_task, minute={7, 37}, run_at_startup=False),
        cron(lifecycle_sweep_task, hour=0, minute=17, run_at_startup=False),
    ]

    redis_settings = get_redis_settings()

    # A single approve can spawn a long-running enrichment (many LLM +
    # embedding calls). Give jobs generous headroom; the orchestrator has
    # its own per-item timeouts.
    # 500 products × ~4s each ≈ 35 min; 2 h covers large bulk uploads safely.
    max_jobs = _computed_max_jobs  # server-sized room (see above), or the 4-job fallback
    job_timeout = 60 * 120    # 2 hours per job
    keep_result = 60 * 60     # keep job result 1h for debugging
    max_tries = 3             # ARQ handles retries with backoff

    on_startup = on_startup
    on_shutdown = on_shutdown
