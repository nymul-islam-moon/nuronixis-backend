"""ARQ cron entry point for the Log Portal maintenance (N50)."""
from __future__ import annotations

import asyncio
import logging

from app.core.database import SessionLocal
from app.modules.ops.services import log_maintenance, test_lab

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


def _purge_testlab() -> int:
    db = SessionLocal()
    try:
        return test_lab.purge_expired(db)
    finally:
        db.close()


async def testlab_log_purge_task(ctx: dict) -> None:
    """Every ~10 minutes: delete Test Lab run logs nobody downloaded within the hour."""
    removed = await asyncio.to_thread(_purge_testlab)
    if removed:
        logger.info("[TESTLAB] removed %d expired run log(s)", removed)
