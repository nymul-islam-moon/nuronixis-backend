"""How long a shop has been with Nuronixis, counted from the day its Page was added (joined).

Day 1 is the day the Page was created. The Meta connection does not change this count.
"""
from __future__ import annotations

from datetime import datetime

from app import models


def days_since(start: datetime) -> int:
    """Calendar days from `start` to today, counting the start day as day 1."""
    return max(1, (datetime.utcnow().date() - start.date()).days + 1)


def for_shop(page: models.Page) -> dict:
    joined = page.created_at or datetime.utcnow()
    return {"joined_at": joined.isoformat() + "Z", "days_with_us": days_since(joined)}
