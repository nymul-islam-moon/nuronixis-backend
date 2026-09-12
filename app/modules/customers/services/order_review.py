"""S8.M11 / S8.M12 — page-owner order-review service (page-scoped).

Pass-through helpers so the page router never imports customer repositories
directly (module-boundary rule 2). Every mutation is page-scoped: an order
belonging to a different page is treated as not-found.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from app import models
from app.constants import OrderStatus
from app.integrations import order_lookup_cache, top_selling_cache
from app.modules.catalog.repositories import product_repo
from app.modules.customers.repositories import (
    customer_checkout_info_repo,
    orders_repo,
)
from app.modules.customers.services import inventory


def list_awaiting_review_for_page(
    db: Session, page_id: uuid.UUID, offset: int = 0, limit: int = 50,
) -> dict:
    rows, total = orders_repo.list_awaiting_review(db, page_id, offset, limit)
    return {"items": rows, "total": total, "offset": offset, "limit": limit}


def _get_scoped(db: Session, order_id: uuid.UUID, page_id: uuid.UUID) -> Optional[models.Order]:
    order = orders_repo.get_order_by_id(db, order_id)
    if order is None or order.page_id != page_id:
        return None
    return order


def approve_for_page(db: Session, order_id: uuid.UUID, page_id: uuid.UUID) -> Optional[models.Order]:
    order = _get_scoped(db, order_id, page_id)
    if order is None or order.status != OrderStatus.AWAITING_ADMIN_REVIEW:
        return None
    order.status = OrderStatus.CONFIRMED
    order.reviewed_at = datetime.utcnow()
    # C3 — this is the moment "sold" is realized. Bump each item's product
    # sold_count so the top-selling ranking reflects reality. Items without
    # a resolved product_id (custom/legacy line items) are skipped. Preorder
    # portions of the original cart live in their own preorder Order (status
    # 'preorder') and never reach approve/reject until converted to
    # awaiting_admin_review — so their sold_count bump happens when this
    # function runs on the promoted order later.
    for item in order.items:
        if item.product_id is not None:
            product_repo.increment_sold_count(db, item.product_id, item.quantity)
    # Save the customer's checkout details so the NEXT order's payment form
    # is pre-filled. Silently skips if any required field is missing.
    customer_checkout_info_repo.upsert_from_order(db, order)
    db.commit()
    db.refresh(order)
    order_lookup_cache.invalidate_for_psid(page_id, order.psid)
    top_selling_cache.invalidate(page_id)
    return order


def reject_for_page(
    db: Session, order_id: uuid.UUID, page_id: uuid.UUID, note: str,
) -> Optional[models.Order]:
    order = _get_scoped(db, order_id, page_id)
    if order is None or order.status != OrderStatus.AWAITING_ADMIN_REVIEW:
        return None
    # Release the stock reserved at order-place. Rejecting an
    # awaiting_admin_review Order only touches items in THAT order — sibling
    # preorder Orders (linked by parent_order_id) keep their own state.
    for item in order.items:
        if item.product_id is not None:
            inventory.release_reserved(db, item.product_id, item.quantity)
    order.status = OrderStatus.REJECTED
    order.admin_note = note
    order.reviewed_at = datetime.utcnow()
    db.commit()
    db.refresh(order)
    order_lookup_cache.invalidate_for_psid(page_id, order.psid)
    return order
