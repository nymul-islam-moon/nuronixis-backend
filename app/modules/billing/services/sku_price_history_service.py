"""SKU price-history read helpers exposed to other modules (rule 2).

Write path lives in each SKU service (server_tier_service /
product_pack_service / message_pack_service) — that's where the old
price is known and the update happens.
"""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy.orm import Session

from app.modules.billing.repositories import sku_price_history_repo


def list_history(
    db: Session,
    *,
    sku_type: Optional[str] = None,
    sku_id: Optional[uuid.UUID] = None,
    offset: int = 0,
    limit: int = 50,
) -> tuple[list, int]:
    return sku_price_history_repo.list_paginated(
        db, sku_type=sku_type, sku_id=sku_id, offset=offset, limit=limit,
    )
