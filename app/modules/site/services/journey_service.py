"""The shop's 3-month journey with Nuronixis, counted in days for the dashboard.

Day 1 is the day the Page was added. The journey is TOTAL_DAYS long; the review invitation opens at REVIEW_DAY
(see review_service). The day is computed on each request, so it moves forward every day.
"""
from __future__ import annotations

from datetime import datetime

from app import models

TOTAL_DAYS = 90
REVIEW_DAY = 14


def for_shop(page: models.Page) -> dict:
    started = page.created_at or datetime.utcnow()
    day = max(1, min((datetime.utcnow() - started).days + 1, TOTAL_DAYS))
    return {"started_at": started.isoformat() + "Z", "day": day, "total_days": TOTAL_DAYS,
            "review_day": REVIEW_DAY, "done": day >= TOTAL_DAYS}
