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


# S8.C1 — is_opted_in / set_opt_status removed. Opt-in / opt-out tracking
# was reversed as part of the CustomerProfile teardown.


def search_customers_across_pages(
    db: Session, query: str, offset: int = 0, limit: int = 50
) -> dict:
    """S3.M3 — admin cross-page customer search. Substring match on PSID /
    name / phone / address. Returns a paginated dict with items enriched
    by the owning page's display name (via a single dictionary lookup on
    all page ids in the result set, no N+1)."""
    rows, total = customer_profile_repo.search_across_pages(db, query, offset, limit)
    if not rows:
        return {"items": [], "total": 0, "offset": offset, "limit": limit}

    # Bulk-look-up owning pages so we don't fire one query per row.
    from app.modules.pages.services import page_service
    page_ids = {r.page_id for r in rows}
    page_map: dict = {}
    for pid in page_ids:
        p = page_service.get_page(db, pid)
        if p:
            page_map[pid] = p.page_name or p.page_username or str(pid)

    items = [
        {
            "id": str(r.id),
            "page_id": str(r.page_id),
            "page_display": page_map.get(r.page_id, str(r.page_id)),
            "psid": r.psid,
            "name": r.name,
            "phone": r.phone,
            "address": r.address,
            "trust_score": float(r.trust_score) if r.trust_score is not None else 0.0,
            "bot_enabled": bool(r.bot_enabled),
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        }
        for r in rows
    ]
    return {"items": items, "total": total, "offset": offset, "limit": limit}
