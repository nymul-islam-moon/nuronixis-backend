"""The shop's 3-month journey with Nuronixis, counted in days for the dashboard.

Day 1 is the day the Page was added. The journey is TOTAL_DAYS long; the review invitation opens at REVIEW_DAY
(see review_service). The day is computed on each request, so it moves forward every day.

Connected days count from the last time the Page was connected to Meta (`meta_connection_verified_at`, set on
connect, cleared on disconnect). Pages connected before that field existed count from when they were added.
"""
from __future__ import annotations

from datetime import datetime

from app import models

TOTAL_DAYS = 90
REVIEW_DAY = 14


def _days_since(start: datetime) -> int:
    """Calendar days from `start` to now, counting the start day as day 1."""
    return max(1, (datetime.utcnow().date() - start.date()).days + 1)


def for_shop(page: models.Page) -> dict:
    started = page.created_at or datetime.utcnow()
    day = min(_days_since(started), TOTAL_DAYS)
    connected = bool(page.is_meta_connected)
    since = (page.meta_connection_verified_at or started) if connected else None
    return {
        "started_at": started.isoformat() + "Z",
        "day": day,
        "total_days": TOTAL_DAYS,
        "review_day": REVIEW_DAY,
        "done": day >= TOTAL_DAYS,
        "connected": connected,
        "connected_since": since.isoformat() + "Z" if since else None,
        "connected_days": _days_since(since) if since else None,
    }
