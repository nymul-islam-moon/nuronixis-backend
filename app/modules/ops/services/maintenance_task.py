"""ARQ cron entry point for the Log Portal maintenance (N50)."""
from __future__ import annotations

import asyncio
import logging

from app.core.database import SessionLocal
from app.modules.ops.services import log_maintenance

logger = logging.getLogger(__name__)


def _run() -> dict:
    db = SessionLocal()
    try:
        return log_maintenance.run(db)
    finally:
        db.close()


async def log_maintenance_task(ctx: dict) -> None:
    summary = await asyncio.to_thread(_run)
    logger.info("[LOGS] maintenance: freed %s bytes, warnings=%s",
                summary["freed_bytes"], summary["warnings"])
