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


def set_opt_status(
    db: Session, profile: models.CustomerProfile, opted_in: bool
) -> models.CustomerProfile:
    """S4.M6 — flip opt-in state. Records opted_out_at when opting out;
    clears it when opting back in."""
    from datetime import datetime
    profile.opted_in = opted_in
    profile.opted_out_at = datetime.utcnow() if not opted_in else None
    db.commit()
    db.refresh(profile)
    return profile


def search_across_pages(
    db: Session, query: str, offset: int = 0, limit: int = 50
) -> tuple[list[models.CustomerProfile], int]:
    """S3.M3 — admin-side search across every page. Matches substring on
    PSID / name / phone / address. Returns (rows, total_count)."""
    from sqlalchemy import or_, func
    q = query.strip().lower()
    if not q:
        return [], 0
    like = f"%{q}%"
    base = db.query(models.CustomerProfile).filter(
        or_(
            func.lower(models.CustomerProfile.psid).like(like),
            func.lower(models.CustomerProfile.name).like(like),
            func.lower(models.CustomerProfile.phone).like(like),
            func.lower(models.CustomerProfile.address).like(like),
        )
    )
    total = base.count()
    rows = (
        base.order_by(models.CustomerProfile.updated_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return rows, total
