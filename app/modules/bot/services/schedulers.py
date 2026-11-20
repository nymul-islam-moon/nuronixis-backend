"""Background maintenance sweeps owned by the bot subsystem.

The scheduled jobs live in ops/services/scheduler_service.py (Console → System → Schedulers) and run as
ARQ cron jobs in the worker. The subscription sweep below is also kept as an in-API loop behind
RUN_SCHEDULERS_IN_API=1 for setups without a worker.
"""
import asyncio
import os

from app.core.database import SessionLocal
import logging

logger = logging.getLogger(__name__)


LIFECYCLE_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60


def run_lifecycle_sweep() -> None:
    """Nightly subscription sweep.

    Two jobs, both driven off the admin-configured retention window
    (GlobalConfig.grace_period_days, edited in the admin settings page and
    re-read on every pass, so a change applies immediately):

      1. A page whose subscription period has ended → GRACE, bot goes silent,
         period closed and its leftovers forfeited.
      2. A page that has been in GRACE for longer than the retention window →
         all of its data is hard-deleted.

    The runtime gate does both inline for pages that are still receiving
    messages; this sweep is what catches pages that have gone completely quiet.
    """
    from app.modules.billing.services import subscription_lifecycle_service

    db = SessionLocal()
    try:
        summary = subscription_lifecycle_service.sweep_lifecycle(db)
        logger.info(f"[SCHEDULER] lifecycle sweep complete: {summary}")
    except Exception as exc:  # noqa: BLE001 — a bad pass must not kill the scheduler
        logger.warning(f"[SCHEDULER] lifecycle sweep failed: {exc}")
    finally:
        db.close()


# ── Legacy in-API loops (only with RUN_SCHEDULERS_IN_API=1) ────────────────

async def _subscription_lifecycle_loop():
    while True:
        await asyncio.to_thread(run_lifecycle_sweep)
        await asyncio.sleep(LIFECYCLE_SWEEP_INTERVAL_SECONDS)


# S8.C6 — _cart_cleanup_loop removed alongside the Cart table.


def start_all():
    """Called from FastAPI's on_event('startup'). The sweeps normally run in
    the ARQ worker; only start them here when explicitly asked to."""
    if os.getenv("RUN_SCHEDULERS_IN_API", "").lower() not in ("1", "true", "yes"):
        logger.info("[SCHEDULER] sweeps run in the ARQ worker (set RUN_SCHEDULERS_IN_API=1 to run them here)")
        return
    asyncio.create_task(_subscription_lifecycle_loop())
