"""Background maintenance loops owned by the billing subsystem.

Post-cache pivot: subscription state transitions (active → grace) happen
inline in the LLM gate (messenger.py `_llm_gate_check`) the moment expiry
is detected. This scheduler exists ONLY to run the grace-window hard-delete
pass so abandoned pages don't sit forever. Weekly cadence is plenty — the
grace window itself is measured in days (see GlobalConfig.grace_period_days).
"""
import asyncio
from datetime import datetime, timedelta, time

from app.core.database import SessionLocal
from app.shared.system_log import system_log
from app.modules.billing.services import subscription_lifecycle_service


def _seconds_until_next_sunday_midnight() -> float:
    """Wall-clock seconds until the next Sunday 00:00 local time. Uses the
    process's local TZ (docker-compose sets APP_TIMEZONE)."""
    now = datetime.now().astimezone()
    # weekday(): Monday=0 … Sunday=6. Want the next Sunday 00:00.
    days_ahead = (6 - now.weekday()) % 7
    if days_ahead == 0 and now.time() >= time.min:
        days_ahead = 7  # already past this week's Sunday midnight → next one
    target_date = (now + timedelta(days=days_ahead)).date()
    target = datetime.combine(target_date, time.min, tzinfo=now.tzinfo)
    delta = (target - now).total_seconds()
    return max(60.0, delta)


async def _subscription_lifecycle_loop():
    """Weekly (Sunday 00:00 local): hard-delete pages whose grace window has
    expired. Everything else is handled inline by the request-time gate."""
    while True:
        wait_seconds = _seconds_until_next_sunday_midnight()
        await asyncio.sleep(wait_seconds)
        db = SessionLocal()
        try:
            summary = subscription_lifecycle_service.sweep_lifecycle(db)
            system_log("subscription_lifecycle_sweep", trigger="scheduler_weekly", **summary)
        except Exception as exc:  # noqa: BLE001
            system_log("subscription_lifecycle_sweep_error",
                       trigger="scheduler_weekly", error=str(exc))
        finally:
            db.close()


def start_all():
    """Register every billing background loop with the current asyncio event
    loop. Called from FastAPI's on_event('startup')."""
    asyncio.create_task(_subscription_lifecycle_loop())
