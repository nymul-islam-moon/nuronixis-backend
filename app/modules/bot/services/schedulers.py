"""Background maintenance loops owned by the bot subsystem.

Runs from FastAPI's startup event (main.py calls start_all). No extra
scheduler dependency — plain asyncio background tasks.
"""
import asyncio
from app.core.database import SessionLocal
from app.modules.bot.services import intent


CACHE_CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60
LIFECYCLE_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60


async def _intent_cache_cleanup_loop():
    """Runs cleanup_intent_cache() once/day for the life of the app."""
    while True:
        db = SessionLocal()
        try:
            intent.cleanup_intent_cache(db)
        finally:
            db.close()
        await asyncio.sleep(CACHE_CLEANUP_INTERVAL_SECONDS)


async def _subscription_lifecycle_loop():
    """Nightly subscription sweep.

    Two jobs, both driven off the admin-configured retention window
    (GlobalConfig.grace_period_days, edited in the admin settings page and
    re-read on every pass, so a change applies immediately):

      1. A page whose subscription period has ended → GRACE, bot goes silent,
         period closed and its leftovers forfeited.
      2. A page that has been in GRACE for longer than the retention window →
         all of its data is hard-deleted.

    The runtime gate does both inline for pages that are still receiving
    messages; this loop is what catches pages that have gone completely quiet.
    """
    from app.modules.billing.services import subscription_lifecycle_service
    from app.shared.system_log import system_log

    from app.modules.customers.services import order_retention

    while True:
        db = SessionLocal()
        try:
            summary = subscription_lifecycle_service.sweep_lifecycle(db)
            system_log("subscription_lifecycle_sweep", trigger="cron", **summary)
        except Exception as exc:  # noqa: BLE001 — a bad pass must not kill the loop
            print(f"[SCHEDULER] lifecycle sweep failed: {exc}", flush=True)
        finally:
            db.close()

        # Order-retention sweep runs in the same 24h beat but on its own
        # session so a lifecycle-sweep exception can't leak state into it.
        db = SessionLocal()
        try:
            deleted = order_retention.sweep_expired_orders(db)
            system_log("order_retention_sweep", trigger="cron", **deleted)
        except Exception as exc:  # noqa: BLE001
            print(f"[SCHEDULER] order retention sweep failed: {exc}", flush=True)
        finally:
            db.close()

        await asyncio.sleep(LIFECYCLE_SWEEP_INTERVAL_SECONDS)


# S8.C6 — _cart_cleanup_loop removed alongside the Cart table.


def start_all():
    """Register every background loop with the current asyncio event loop.
    Called from FastAPI's on_event('startup')."""
    asyncio.create_task(_intent_cache_cleanup_loop())
    asyncio.create_task(_subscription_lifecycle_loop())


def seed_static_phrases():
    """Seed the static-phrase table if it isn't populated yet. Runs at
    process boot (before FastAPI accepts traffic)."""
    db = SessionLocal()
    try:
        intent.seed_static_phrases(db)
    finally:
        db.close()
