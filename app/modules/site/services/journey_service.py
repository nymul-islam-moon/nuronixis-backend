"""How long a Page has been connected to Nuronixis, for the dashboard.

The connection starts when the Page connects to Meta (`meta_connection_verified_at`, set on connect, cleared on
disconnect). Pages connected before that field existed count from when they were added. Day 1 is the day of
connection (calendar days).
"""
from __future__ import annotations

from datetime import datetime

from app import models


def connected_since(page: models.Page) -> datetime | None:
    """When the Page's current connection started; None while it is not connected."""
    if not page.is_meta_connected:
        return None
    return page.meta_connection_verified_at or page.created_at


def days_since(start: datetime) -> int:
    """Calendar days from `start` to today, counting the start day as day 1."""
    return max(1, (datetime.utcnow().date() - start.date()).days + 1)


def for_shop(page: models.Page) -> dict:
    since = connected_since(page)
    return {
        "connected": since is not None,
        "connected_since": since.isoformat() + "Z" if since else None,
        "connected_days": days_since(since) if since else None,
    }
