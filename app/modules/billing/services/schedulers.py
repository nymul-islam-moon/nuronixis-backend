"""Background maintenance loops owned by the billing subsystem.

Registered from FastAPI's startup event (main.py calls start_all). Plain
asyncio loops — same pattern as modules/bot/services/schedulers.py, no extra
scheduler dependency.

S6.M1  — daily server_status sweep (active | grace | lapsed transitions).
S6.M14 — subscription lifecycle sweep (ACTIVE/HALTED → GRACE, GRACE → hard
         delete). Shares the same 24-h cadence.
"""
import asyncio

from app.core.database import SessionLocal
from app.shared.system_log import system_log
from app.modules.billing.services import (
    page_account_service,
    subscription_lifecycle_service,
)


SERVER_STATUS_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60
LIFECYCLE_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60


async def _server_status_sweep_loop():
    """Runs sweep_server_statuses() once/day for the life of the app."""
    while True:
        db = SessionLocal()
        try:
            summary = page_account_service.sweep_server_statuses(db)
            system_log("server_status_sweep", trigger="scheduler", **summary)
        except Exception as exc:  # noqa: BLE001 — log + keep the loop alive
            system_log("server_status_sweep_error", trigger="scheduler", error=str(exc))
        finally:
            db.close()
        await asyncio.sleep(SERVER_STATUS_SWEEP_INTERVAL_SECONDS)


async def _subscription_lifecycle_loop():
    """S6.M14/M15 — once/day: drive ACTIVE→HALTED→GRACE→deleted transitions."""
    while True:
        db = SessionLocal()
        try:
            summary = subscription_lifecycle_service.sweep_lifecycle(db)
            system_log("subscription_lifecycle_sweep", trigger="scheduler", **summary)
        except Exception as exc:  # noqa: BLE001
            system_log("subscription_lifecycle_sweep_error", trigger="scheduler", error=str(exc))
        finally:
            db.close()
        await asyncio.sleep(LIFECYCLE_SWEEP_INTERVAL_SECONDS)


def start_all():
    """Register every billing background loop with the current asyncio event
    loop. Called from FastAPI's on_event('startup')."""
    asyncio.create_task(_server_status_sweep_loop())
    asyncio.create_task(_subscription_lifecycle_loop())
