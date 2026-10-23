"""Background maintenance sweeps owned by the bot subsystem.

S13b — the sweeps run as ARQ cron jobs in the worker (see
app/worker_settings.py), so they run once per interval no matter how many
API processes are started. The old in-API asyncio loops are kept behind
RUN_SCHEDULERS_IN_API=1 for setups without a worker.
"""
import asyncio
import os

from app.core.database import SessionLocal
from app.modules.bot.services import intent


LIFECYCLE_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60
ORDER_CLEANUP_INTERVAL_SECONDS = 60 * 60  # hourly — respects 24h deadline within ~1h
MESSAGE_RETENTION_INTERVAL_SECONDS = 6 * 60 * 60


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
        print(f"[SCHEDULER] lifecycle sweep complete: {summary}", flush=True)
    except Exception as exc:  # noqa: BLE001 — a bad pass must not kill the scheduler
        print(f"[SCHEDULER] lifecycle sweep failed: {exc}", flush=True)
    finally:
        db.close()


def run_order_cleanup_sweep() -> None:
    """Hourly sweep: deletes every order group whose 24h window has elapsed."""
    from app.modules.customers.services import order_cleanup

    db = SessionLocal()
    try:
        summary = order_cleanup.sweep_cleanup_orders(db)
        print(f"[SCHEDULER] order cleanup sweep complete: {summary}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[SCHEDULER] order cleanup sweep failed: {exc}", flush=True)
    finally:
        db.close()


# ── ARQ cron entry points (registered in worker_settings.WorkerSettings) ───

async def lifecycle_sweep_task(ctx: dict) -> None:
    await asyncio.to_thread(run_lifecycle_sweep)


async def order_cleanup_task(ctx: dict) -> None:
    await asyncio.to_thread(run_order_cleanup_sweep)


def run_tester_purge_sweep() -> None:
    """Hourly: delete Bot Tester customers' data older than 24 hours."""
    from app.modules.bot.services import tester_service

    db = SessionLocal()
    try:
        summary = tester_service.purge(db)
        print(f"[SCHEDULER] tester data purge complete: {summary}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[SCHEDULER] tester data purge failed: {exc}", flush=True)
    finally:
        db.close()


async def tester_purge_task(ctx: dict) -> None:
    await asyncio.to_thread(run_tester_purge_sweep)


def run_flag_purge_sweep() -> None:
    """Hourly: erase the owner's fake-order flags whose days have ended."""
    from app.modules.customers.services import flag_service

    db = SessionLocal()
    try:
        n = flag_service.purge_expired(db)
        if n:
            print(f"[SCHEDULER] expired flags erased: {n}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[SCHEDULER] flag purge failed: {exc}", flush=True)
    finally:
        db.close()


async def flag_purge_task(ctx: dict) -> None:
    await asyncio.to_thread(run_flag_purge_sweep)


# ── Legacy in-API loops (only with RUN_SCHEDULERS_IN_API=1) ────────────────

async def _subscription_lifecycle_loop():
    while True:
        await asyncio.to_thread(run_lifecycle_sweep)
        await asyncio.sleep(LIFECYCLE_SWEEP_INTERVAL_SECONDS)


async def _order_cleanup_loop():
    while True:
        await asyncio.to_thread(run_order_cleanup_sweep)
        await asyncio.sleep(ORDER_CLEANUP_INTERVAL_SECONDS)


async def _message_retention_loop():
    """Every 6 h: delete stored customer message text older than
    MESSAGE_RETENTION_DAYS (see services/retention.py)."""
    from app.modules.bot.services import retention

    while True:
        db = SessionLocal()
        try:
            summary = retention.sweep_message_retention(db)
            print(f"[SCHEDULER] message retention sweep complete: {summary}", flush=True)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            print(f"[SCHEDULER] message retention sweep failed: {exc}", flush=True)
        finally:
            db.close()

        await asyncio.sleep(MESSAGE_RETENTION_INTERVAL_SECONDS)


# S8.C6 — _cart_cleanup_loop removed alongside the Cart table.


def start_all():
    """Called from FastAPI's on_event('startup'). The sweeps normally run in
    the ARQ worker; only start them here when explicitly asked to."""
    if os.getenv("RUN_SCHEDULERS_IN_API", "").lower() not in ("1", "true", "yes"):
        print("[SCHEDULER] sweeps run in the ARQ worker (set RUN_SCHEDULERS_IN_API=1 to run them here)", flush=True)
        return
    asyncio.create_task(_subscription_lifecycle_loop())
    asyncio.create_task(_order_cleanup_loop())
    asyncio.create_task(_message_retention_loop())


def seed_static_phrases():
    """Seed the static-phrase table if it isn't populated yet. Runs at
    process boot (before FastAPI accepts traffic)."""
    db = SessionLocal()
    try:
        intent.seed_static_phrases(db)
    finally:
        db.close()
