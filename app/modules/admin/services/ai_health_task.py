"""ARQ cron: check the active AI API key every 10 minutes, so a dead key shows up even at night."""
import asyncio
import logging

from app.core.database import SessionLocal
from app.modules.admin.services import ai_health_service

logger = logging.getLogger(__name__)


def _run() -> str | None:
    db = SessionLocal()
    try:
        return ai_health_service.run_scheduled_check(db)
    finally:
        db.close()


async def ai_api_check_task(ctx: dict) -> None:
    status = await asyncio.to_thread(_run)
    logger.info("[AI-CHECK] scheduled check: %s", status or "no active key")
