"""Page-owner order-review service (page-scoped).

Pass-through helpers so the page router never imports customer repositories
directly. Every mutation is page-scoped: an order belonging to a different
page is treated as not-found.

Actions available to the owner:
  - approve_for_page          → status → confirmed
  - delete_order              → nukes Order + order_items + matching
                                customer_checkout_info row (if that row was
                                created by this order)
  - mark_payment_correction   → clears payment fields, flips status to
                                awaiting_payment_correction, sends the
                                customer a new payment form via Messenger.
                                Guarded by the Meta 24h messaging window.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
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


META_MESSAGING_WINDOW = timedelta(hours=24)


class MetaWindowClosed(Exception):
    """Raised by mark_payment_correction_needed when the customer's last
    inbound message is older than the Meta 24h messaging window. The
    router surfaces this as a 409 so the frontend can show a helpful
    inline error."""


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
    # This is the moment "sold" is realized — bump each item's product
    # sold_count so top-selling reflects reality. customer_checkout_info
    # is written at order submission (insert-if-absent), not here.
    for item in order.items:
        if item.product_id is not None:
            product_repo.increment_sold_count(db, item.product_id, item.quantity)
    db.commit()
    db.refresh(order)
    order_lookup_cache.invalidate_for_psid(page_id, order.psid)
    top_selling_cache.invalidate(page_id)
    return order


def delete_order(db: Session, order_id: uuid.UUID, page_id: uuid.UUID) -> bool:
    """Owner-initiated full delete: order + order_items + matching
    customer_checkout_info row (only if that row was created by this order
    — a returning customer's prior row has a different order_id and stays).
    Also releases any stock this order held."""
    order = _get_scoped(db, order_id, page_id)
    if order is None:
        return False
    # Release stock reservations for lines that held stock (preorder lines
    # never held any). release_reserved is a no-op for null product_id.
    if order.status != OrderStatus.PREORDER:
        for item in order.items:
            if item.product_id is not None:
                inventory.release_reserved(db, item.product_id, item.quantity)
    customer_checkout_info_repo.delete_by_order_id(db, order.id)
    psid = order.psid
    db.delete(order)  # cascades to order_items
    db.commit()
    order_lookup_cache.invalidate_for_psid(page_id, psid)
    return True


def mark_payment_correction_needed(
    db: Session, order_id: uuid.UUID, page_id: uuid.UUID,
) -> Optional[models.Order]:
    """Owner clicked "Wrong Payment Data" on a section row. Since payment
    is shared across every section in the group, this clears payment on
    the parent OrderGroup and flips every section (normal + preorder)
    to awaiting_payment_correction together.

    Returns the section the owner clicked on (for the router's message
    template compatibility) or None if not found or not correctable.

    Raises MetaWindowClosed if the customer's last inbound message is
    older than 24h — Meta would reject the outbound anyway."""
    order = _get_scoped(db, order_id, page_id)
    if order is None:
        return None
    if order.status not in (
        OrderStatus.AWAITING_ADMIN_REVIEW,
        OrderStatus.AWAITING_PAYMENT_CORRECTION,
    ):
        return None
    # Meta 24h window check — look up the customer's conversation session.
    session = (
        db.query(models.ConversationSession)
        .filter(
            models.ConversationSession.page_id == page_id,
            models.ConversationSession.psid == order.psid,
        )
        .first()
    )
    if session is None or session.last_message_at is None:
        raise MetaWindowClosed()
    if datetime.utcnow() - session.last_message_at > META_MESSAGING_WINDOW:
        raise MetaWindowClosed()

    now = datetime.utcnow()
    group = order.group
    if group is not None:
        group.payment_phone = None
        group.transaction_id = None
        group.payment_method = None
        group.updated_at = now
        for sec in group.sections:
            if sec.status in (
                OrderStatus.AWAITING_ADMIN_REVIEW,
                OrderStatus.AWAITING_PAYMENT_CORRECTION,
            ):
                sec.status = OrderStatus.AWAITING_PAYMENT_CORRECTION
                # Dual-write compat until Order columns are dropped.
                sec.payment_phone = None
                sec.transaction_id = None
                sec.payment_method = None
                sec.updated_at = now
    else:
        # Legacy row with no group yet (shouldn't happen post-backfill).
        order.status = OrderStatus.AWAITING_PAYMENT_CORRECTION
        order.payment_phone = None
        order.transaction_id = None
        order.payment_method = None
        order.updated_at = now
    db.commit()
    db.refresh(order)
    order_lookup_cache.invalidate_for_psid(page_id, order.psid)
    return order
