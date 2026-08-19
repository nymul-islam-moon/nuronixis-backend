"""Background maintenance loops owned by the billing subsystem.

Registered from FastAPI's startup event (main.py calls start_all). Plain
asyncio loops — same pattern as modules/bot/services/schedulers.py, no extra
scheduler dependency.

S6.M14 / M15 — subscription lifecycle sweep runs at LOCAL midnight every
night (server TZ = APP_TIMEZONE, defaults to Asia/Dhaka in docker-compose).
Sleeping until the next midnight instead of a fixed 24 h interval self-
corrects any drift from startup time / DST / manual restarts.
"""
import asyncio
from datetime import datetime, timedelta, time

from app.core.database import SessionLocal
from app.shared.system_log import system_log
from app.modules.billing.services import subscription_lifecycle_service


def _seconds_until_next_midnight() -> float:
    """Wall-clock seconds until the next local 00:00:00. Uses the process's
    local TZ (set by docker-compose from APP_TIMEZONE), so admins reading
    system logs see the sweep line up with their calendar day boundary."""
    now = datetime.now().astimezone()
    tomorrow = (now + timedelta(days=1)).date()
    next_midnight = datetime.combine(tomorrow, time.min, tzinfo=now.tzinfo)
    delta = (next_midnight - now).total_seconds()
    # Belt-and-suspenders: never sleep less than a minute (avoids a hot loop
    # in the pathological case where the clock jumps forward mid-tick).
    return max(60.0, delta)


async def _subscription_lifecycle_loop():
    """S6.M14/M15 — nightly at local midnight: drive ACTIVE→HALTED→GRACE→
    deleted transitions. On boot, waits until the next midnight before the
    first run so we don't spam-sweep on every restart."""
    while True:
        wait_seconds = _seconds_until_next_midnight()
        await asyncio.sleep(wait_seconds)
        db = SessionLocal()
        try:
            summary = subscription_lifecycle_service.sweep_lifecycle(db)
            system_log("subscription_lifecycle_sweep", trigger="scheduler_midnight", **summary)
        except Exception as exc:  # noqa: BLE001
            system_log("subscription_lifecycle_sweep_error",
                       trigger="scheduler_midnight", error=str(exc))
        finally:
            db.close()


def start_all():
    """Register every billing background loop with the current asyncio event
    loop. Called from FastAPI's on_event('startup')."""
    asyncio.create_task(_subscription_lifecycle_loop())
