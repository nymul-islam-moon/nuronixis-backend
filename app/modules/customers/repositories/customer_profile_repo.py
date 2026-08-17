"""Repository for CustomerProfile — per-(page, psid) customer lookup.

CustomerProfile rows are page-scoped and unique on (page_id, psid). The bot
webhook creates a row on the first message from a psid and reads it on every
later message; those queries live here.
"""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy.orm import Session

from app import models


def get_by_page_and_psid(
    db: Session, page_id: uuid.UUID, psid: str
) -> Optional[models.CustomerProfile]:
    """Return the CustomerProfile row for a given (page_id, psid), or None."""
    return (
        db.query(models.CustomerProfile)
        .filter(
            models.CustomerProfile.page_id == page_id,
            models.CustomerProfile.psid == psid,
        )
        .first()
    )


