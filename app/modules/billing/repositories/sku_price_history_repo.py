"""Repository for SkuPriceHistory (S5.M2).

Insert-only audit log of price_cents changes across ServerAccessTier,
ProductPack, MessagePack. Read-side supports optional filters by
sku_type + sku_id for the admin history panel.
"""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy.orm import Session

from app import models


def record_change(
    db: Session,
    *,
    sku_type: str,
    sku_id: uuid.UUID,
    sku_code: str,
    old_price_cents: int,
    new_price_cents: int,
    changed_by_admin_id: Optional[uuid.UUID] = None,
) -> models.SkuPriceHistory:
    row = models.SkuPriceHistory(
        sku_type=sku_type,
        sku_id=sku_id,
        sku_code=sku_code,
        old_price_cents=old_price_cents,
        new_price_cents=new_price_cents,
        changed_by_admin_id=changed_by_admin_id,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def list_paginated(
    db: Session,
    *,
    sku_type: Optional[str] = None,
    sku_id: Optional[uuid.UUID] = None,
    offset: int = 0,
    limit: int = 50,
) -> tuple[list[models.SkuPriceHistory], int]:
    q = db.query(models.SkuPriceHistory)
    if sku_type:
        q = q.filter(models.SkuPriceHistory.sku_type == sku_type)
    if sku_id:
        q = q.filter(models.SkuPriceHistory.sku_id == sku_id)
    total = q.count()
    rows = (
        q.order_by(models.SkuPriceHistory.changed_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return rows, total
