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
from app.integrations import customer_behavior, order_lookup_cache, top_selling_cache
from app.modules.catalog.repositories import product_repo
from app.modules.customers.repositories import (
    customer_checkout_info_repo,
    orders_repo,
)
from app.modules.customers.services import checkout_info_service, inventory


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


def psid_of_order(db: Session, order_id: uuid.UUID) -> Optional[str]:
    """Messenger id of the customer who placed this order section, or None."""
    order = orders_repo.get_order_by_id(db, order_id)
    return order.group.psid if order is not None and order.group is not None else None


def approve_for_page(db: Session, order_id: uuid.UUID, page_id: uuid.UUID) -> Optional[models.Order]:
    """Approve a single section (normal or preorder). Sibling sections
    on the same group are unaffected. The `sold` count is bumped per
    line here — the moment approval realises the sale.

    If the approved section is the group's Normal one, stamp
    group.normal_confirmed_at so the preorder auto-promotion job knows
    a Normal has already been approved on this group and switches to
    the legacy status-flip flow for any leftover preorder lines."""
    order = _get_scoped(db, order_id, page_id)
    if order is None or order.status != OrderStatus.AWAITING_ADMIN_REVIEW:
        return None
    now = datetime.utcnow()
    order.status = OrderStatus.CONFIRMED
    order.reviewed_at = now
    for item in order.items:
        if item.product_id is not None:
            product_repo.increment_sold_count(db, item.product_id, item.quantity)
    if order.section == "normal" and order.group is not None:
        order.group.normal_confirmed_at = now
    psid = order.group.psid
    checkout_info_service.remember_approved(db, order.group, order.id)
    db.commit()
    db.refresh(order)
    order_lookup_cache.invalidate_for_psid(page_id, psid)
    top_selling_cache.invalidate(page_id)
    customer_behavior.record(page_id, psid, "order_approved")   # a real buyer: score goes down
    return order


def delete_order(db: Session, order_id: uuid.UUID, page_id: uuid.UUID) -> bool:
    """Owner-initiated full delete of a section. Releases stock held by
    that section's items (preorder items hold no stock). If this was the
    only section under the group, the group is deleted too — cascading
    to any customer_checkout_info row created by this checkout."""
    order = _get_scoped(db, order_id, page_id)
    if order is None:
        return False
    if order.status != OrderStatus.PREORDER:
        for item in order.items:
            if item.product_id is not None:
                inventory.release_reserved(db, item.product_id, item.quantity)
    group = order.group
    psid = group.psid
    db.delete(order)
    db.flush()
    # If the group has no sections left, remove the group entirely (and
    # its customer_checkout_info row via the ON DELETE CASCADE on the
    # order_id FK will have been handled below).
    remaining = (
        db.query(models.Order)
        .filter(models.Order.group_id == group.id)
        .count()
    )
    if remaining == 0:
        customer_checkout_info_repo.delete_by_order_id(db, order.id)
        db.delete(group)
    db.commit()
    order_lookup_cache.invalidate_for_psid(page_id, psid)
    return True


def mark_payment_correction_needed(
    db: Session, order_id: uuid.UUID, page_id: uuid.UUID,
) -> Optional[models.Order]:
    """Owner clicked "Wrong Payment Data" on a section row. Payment is
    shared across sections, so this clears payment on the parent
    OrderGroup and flips every section (normal + preorder) to
    awaiting_payment_correction together.

    Returns the section the owner clicked on for the router's message
    template. Raises MetaWindowClosed if the customer's last inbound
    message is older than 24h."""
    order = _get_scoped(db, order_id, page_id)
    if order is None:
        return None
    if order.status not in (
        OrderStatus.AWAITING_ADMIN_REVIEW,
        OrderStatus.AWAITING_PAYMENT_CORRECTION,
    ):
        return None
    group = order.group
    session = (
        db.query(models.ConversationSession)
        .filter(
            models.ConversationSession.page_id == page_id,
            models.ConversationSession.psid == group.psid,
        )
        .first()
    )
    if session is None or session.last_message_at is None:
        raise MetaWindowClosed()
    if datetime.utcnow() - session.last_message_at > META_MESSAGING_WINDOW:
        raise MetaWindowClosed()

    now = datetime.utcnow()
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
            sec.updated_at = now
    db.commit()
    db.refresh(order)
    order_lookup_cache.invalidate_for_psid(page_id, group.psid)
    return order
