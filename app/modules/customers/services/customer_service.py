"""Customer service — cross-module read helpers so other modules never
import from modules.customers.repositories directly (module-boundary rule 2).

Currently exposes just the per-(page, psid) profile lookup used by the bot
messenger flow; extend as more customer-side reads become cross-module needs.
"""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy.orm import Session

from app import models
from app.modules.customers.repositories import customer_profile_repo


def get_profile_by_page_and_psid(
    db: Session, page_id: uuid.UUID, psid: str
) -> Optional[models.CustomerProfile]:
    return customer_profile_repo.get_by_page_and_psid(db, page_id, psid)
