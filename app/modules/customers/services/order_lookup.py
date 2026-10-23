"""Read-only order lookups for other modules (the bot) — go through here, not the repository."""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app import models
from app.modules.customers.repositories import orders_repo


def latest_order_section(db: Session, page_id: uuid.UUID, psid: str) -> models.Order | None:
    """Primary section of the customer's most recent order on this page, or None."""
    return orders_repo.find_recent_section_by_psid(db, page_id, psid)
