"""S7.M1 — ARQ worker entrypoint.

Invoked in the arq-worker container as:

    arq app.worker_settings.WorkerSettings

`WorkerSettings.functions` is the task registry — every coroutine here
must be enqueued by name from the API side via `arq_queue.get_arq_pool()`.
"""
from __future__ import annotations

import asyncio
import logging

from app.core import log_portal
from app.core.settings import settings
from app.integrations.arq_queue import (
    WORKER_HEARTBEAT_INTERVAL_SECONDS, cron, func, get_redis_settings, job_ended, job_started,
    write_worker_heartbeat,
)
from app.modules.catalog.services.enrichment_worker import (
    enrich_upload_task,
    enrich_bulk_task,
)
from app.modules.catalog.services.csv_import_worker import import_csv_rows_task
from app.modules.bot.services.webhook_worker import (
    CONVERSATION_MAX_TRIES, flush_combined_messages_task, process_webhook_event_task,
)
from app.modules.pages.services.meta_compliance_service import meta_data_deletion_task
from app.modules.ops.services import error_tracker
from app.modules.ops.services import log_maintenance
from app.modules.ops.services.scheduler_service import (
    AUTO_CRON, AUTO_TASKS, dispatch_exact, exact_steps_task, run_scheduled_job_task, scheduled_run_task,
    EXACT_CHECK_SECONDS, check_guards, logs_guard_task,
)

# N50 — this process's logs go to logs/system/worker/, its errors (including
# failed jobs, which ARQ logs with logger.exception) to the error tracker.
log_portal.setup("worker")
log_portal.set_error_sink(error_tracker.record)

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


async def _heartbeat_loop(redis) -> None:
    """N50 — liveness for the System Monitor. A plain background task, not a
    cron job, so it keeps beating while every job slot is busy."""
    while True:
        try:
            await write_worker_heartbeat(redis, _computed_max_jobs)
        except Exception as exc:  # noqa: BLE001 — Redis blip: try again next tick
            logger.warning("[ARQ:worker] heartbeat failed: %s", exc)
        await asyncio.sleep(WORKER_HEARTBEAT_INTERVAL_SECONDS)


async def _exact_loop(redis) -> None:
    """Every EXACT_CHECK_SECONDS, with no database work: read the Maintenance due list in Redis and start Page
    deletions / subscription changes when one is due, and check the log guards (free disk, log folder size)."""
    tick = 0
    while True:
        try:
            await dispatch_exact(redis)
            await check_guards(redis, tick)
        except Exception as exc:  # noqa: BLE001 — Redis blip: try again next time
            logger.warning("[ARQ:worker] exact-time check failed: %s", exc)
        tick += 1
        await asyncio.sleep(EXACT_CHECK_SECONDS)


async def on_startup(ctx: dict) -> None:
    logger.info("[ARQ:worker] startup — functions=%s max_jobs=%d",
                [_task_name(f) for f in WorkerSettings.functions], WorkerSettings.max_jobs)
    ctx["heartbeat_task"] = asyncio.create_task(_heartbeat_loop(ctx["redis"]))
    ctx["exact_task"] = asyncio.create_task(_exact_loop(ctx["redis"]))
    # Conversation Logs were removed: erase any message files left on disk.
    erased = await asyncio.to_thread(log_maintenance.erase_legacy_page_logs)
    if erased:
        logger.info("[PRIVACY] erased %d old conversation log file(s)", erased)
    # Pages connected before message echoes existed are subscribed to them once.
    from app.modules.pages.services import webhook_subscription_service
    await asyncio.to_thread(webhook_subscription_service.resubscribe_connected_pages)
    # Maintenance: read every step's next due time from Postgres into Redis (the due list is only a reminder;
    # Postgres stays the source, so a lost list is rebuilt here and before any run).
    from app.modules.ops.services import maintenance_service, scheduler_service
    await asyncio.to_thread(maintenance_service.recompute_due_on_start)
    # The order export's one-time queue job (the same time queues nothing twice, so every worker may ask).
    await scheduler_service.ensure_scheduled(ctx["redis"])


async def on_shutdown(ctx: dict) -> None:
    for name in ("heartbeat_task", "exact_task"):
        task = ctx.get(name)
        if task:
            task.cancel()
    logger.info("[ARQ:worker] shutdown")


class WorkerSettings:
    functions = [
        enrich_upload_task,
        enrich_bulk_task,
        import_csv_rows_task,
        # S3 — own retry budget: waiting for the per-customer lock uses Retry.
        func(process_webhook_event_task, max_tries=CONVERSATION_MAX_TRIES + 1),
        # Waits while the customer keeps typing (each wait is one Retry).
        func(flush_combined_messages_task, max_tries=200),
        meta_data_deletion_task,
        func(run_scheduled_job_task, timeout=3600),
        func(scheduled_run_task, timeout=3600),     # the order export, queued for its exact time
        func(exact_steps_task, timeout=3600),       # Page deletions and plan changes at their exact time
        func(logs_guard_task, timeout=600),         # early log cleanup when the disk or the log budget is over
    ]

    # Console → System → Schedulers lists every one of these. The order export is not a cron: it is a one-time
    # queue job set for the exact time the super admin chose (scheduler_service.ensure_scheduled). The hourly
    # Maintenance job runs every cleanup step in turn (maintenance_service) and is the safety net for the
    # export. No run_at_startup: that is NOT de-duplicated, so every worker would run it.
    cron_jobs = [
        *[cron(task, run_at_startup=False, timeout=3600, **AUTO_CRON(key)) for key, task in AUTO_TASKS.items()],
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
    # N55 — record running jobs for the live worker monitor.
    on_job_start = job_started
    on_job_end = job_ended
