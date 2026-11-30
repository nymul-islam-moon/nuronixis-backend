"""Page-owner order-review service (page-scoped).

Pass-through helpers so the page router never imports customer repositories
directly. Every mutation is page-scoped: an order belonging to a different
page is treated as not-found.

Actions available to the owner:
  - approve_for_page          → status → confirmed (takes the stock now when the
                                section holds none: preorders, orders fetched back
                                from the Google Sheet)
  - cancel_for_page           → status → cancelled, reserved stock goes back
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
from app.modules.bot.services import intent
from app.modules.catalog.services import product_service
from app.modules.customers.repositories import inventory_repo, orders_repo
from app.modules.customers.services import inventory, order_totals


META_MESSAGING_WINDOW = timedelta(hours=24)


class NotEnoughStock(Exception):
    """Approving would take more stock than the product has, or a product of the order no longer exists
    (preorders and fetched orders take their stock at approval)."""


# Sections whose items hold reserved stock (when stock_held): cancelling or exporting gives it back.
RESERVING = (OrderStatus.AWAITING_ADMIN_REVIEW, OrderStatus.AWAITING_PAYMENT_CORRECTION)
APPROVABLE = (OrderStatus.AWAITING_ADMIN_REVIEW, OrderStatus.PREORDER)
CANCELLABLE = (OrderStatus.AWAITING_ADMIN_REVIEW, OrderStatus.AWAITING_PAYMENT_CORRECTION, OrderStatus.PREORDER)


def holds_stock(order: models.Order) -> bool:
    return bool(order.stock_held) and order.status in RESERVING


def _take_stock(db: Session, order: models.Order) -> None:
    """Take this section's quantities from stock now, all or nothing (raises NotEnoughStock)."""
    for item in order.items:
        if not item.quantity:
            continue
        product = inventory_repo.get_product_for_update(db, item.product_id) if item.product_id else None
        if product is None:
            db.rollback()
            raise NotEnoughStock(f'"{item.product_name}" no longer exists in your products, so this order '
                                 f"cannot be approved. Cancel it instead.")
        have = max(0, int(product.stock or 0))
        if have < int(item.quantity):
            db.rollback()
            raise NotEnoughStock(f'Not enough stock for "{item.product_name}": {have} left, '
                                 f"this order needs {int(item.quantity)}. Add stock first.")
        product.stock = have - int(item.quantity)
        db.add(product)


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
    """Approve a single section (normal or preorder). Sibling sections on the same group are unaffected.
    A section that holds no stock (a preorder, or an order fetched back from the sheet) takes it now;
    raises NotEnoughStock when there is not enough. The `sold` count is bumped per line here.

    Approving the group's Normal section stamps group.normal_confirmed_at so the preorder
    auto-promotion keeps any leftover preorder lines as their own section."""
    order = _get_scoped(db, order_id, page_id)
    if order is None or order.status not in APPROVABLE:
        return None
    if not order.stock_held or order.status == OrderStatus.PREORDER:
        _take_stock(db, order)
        order.stock_held = True
    now = datetime.utcnow()
    order.status = OrderStatus.CONFIRMED
    order.reviewed_at = now
    for item in order.items:
        if item.product_id is not None:
            product_service.increment_sold_count(db, item.product_id, item.quantity)
    if order.section == "normal" and order.group is not None:
        order.group.normal_confirmed_at = now
    psid = order.group.psid
    if not psid.startswith("test-"):                    # the Bot Tester's orders are not real
        order_totals.record_completed(db, page_id, order.total_price, order.group.customer_phone)
    db.commit()
    db.refresh(order)
    order_lookup_cache.invalidate_for_psid(page_id, psid)
    top_selling_cache.invalidate(page_id)
    customer_behavior.record(page_id, psid, "order_approved")   # a real buyer: score goes down
    return order


def release_stock(db: Session, order: models.Order) -> int:
    """Give back the stock this section reserved (if it holds any). Caller commits. Returns units."""
    if not holds_stock(order):
        return 0
    units = 0
    for item in order.items:
        if item.product_id is not None and item.quantity:
            inventory.release_reserved(db, item.product_id, item.quantity)
            units += int(item.quantity)
    order.stock_held = False
    return units


def cancel_for_page(db: Session, order_id: uuid.UUID, page_id: uuid.UUID) -> Optional[models.Order]:
    """The owner cancels a section that is not approved yet. Its reserved stock goes back; the section stays
    (as cancelled) until the daily export moves it to the owner's sheet."""
    order = _get_scoped(db, order_id, page_id)
    if order is None or order.status not in CANCELLABLE:
        return None
    release_stock(db, order)
    order.status = OrderStatus.CANCELLED
    order.reviewed_at = datetime.utcnow()
    psid = order.group.psid
    db.commit()
    db.refresh(order)
    order_lookup_cache.invalidate_for_psid(page_id, psid)
    return order


def delete_order(db: Session, order_id: uuid.UUID, page_id: uuid.UUID) -> bool:
    """Remove a section for good (customer data erasure, Bot Tester). Gives back stock it still holds and
    removes the group when it was the last section."""
    order = _get_scoped(db, order_id, page_id)
    if order is None:
        return False
    release_stock(db, order)
    group = order.group
    psid = group.psid
    db.delete(order)
    db.flush()
    if orders_repo.count_sections(db, group.id) == 0:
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
    # Meta only lets the page answer within 24 hours of the customer's last message.
    if not intent.is_within_24h_window(db, group.psid, page_id):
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
