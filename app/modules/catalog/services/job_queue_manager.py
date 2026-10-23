"""Concurrency limiter for the enrichment pipeline.

Rate limiting is now handled by the Redis-backed sliding-window limiter in
`app.integrations.redis_rate_limiter`. This module only controls how many
products may be enriched *concurrently* within a single ARQ job.

Default: 20 concurrent products per job.
Override: set ENRICHMENT_CONCURRENCY env var.
"""
from __future__ import annotations

import asyncio
import logging
import os

logger = logging.getLogger(__name__)

MAX_CONCURRENT: int = int(os.getenv("ENRICHMENT_CONCURRENCY", "20"))


class JobQueueManager:
    """Semaphore-based concurrency gate — one instance per ARQ job."""

    def __init__(self) -> None:
        self._sem = asyncio.Semaphore(MAX_CONCURRENT)
        self._active = 0

    async def acquire_enrichment_slot(self) -> None:
        await self._sem.acquire()
        self._active += 1
        logger.debug("[CONCURRENCY] slot acquired — active=%d/%d", self._active, MAX_CONCURRENT)

    def release_enrichment_slot(self) -> None:
        self._sem.release()
        self._active = max(0, self._active - 1)

    async def acquire_llm_quota(self) -> None:
        """No-op: LLM rate limiting is handled by redis_rate_limiter inside enrich_product."""

    def get_status(self) -> dict:
        return {"active": self._active, "max_concurrent": MAX_CONCURRENT}
