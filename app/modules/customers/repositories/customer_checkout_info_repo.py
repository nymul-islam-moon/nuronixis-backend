"""Repository for CustomerCheckoutInfo — the (page, psid) → saved
checkout-form fields table.

Written at ORDER SUBMISSION time (insert-if-absent), never updated.
Read on subsequent form builds so returning customers don't retype
name/phone/address. One row per (page, psid); a link to the Order
that created the row is preserved via `order_id` for admin traceability
and for owner-initiated delete semantics.
"""
from __future__ import annotations

import uuid
from typing import List, Optional

from sqlalchemy.orm import Session

from app import models


def get_for_psid(
    db: Session, page_id: uuid.UUID, psid: str,
) -> Optional[models.CustomerCheckoutInfo]:
    """Return the saved checkout row for this customer on this page, or None
    if they've never placed an order yet."""
    return (
        db.query(models.CustomerCheckoutInfo)
        .filter(
            models.CustomerCheckoutInfo.page_id == page_id,
            models.CustomerCheckoutInfo.psid == psid,
        )
        .first()
    )


def insert_if_absent_from_order(db: Session, order: models.Order) -> None:
    """Insert a customer_checkout_info row for the customer that placed
    `order`. Prefers the parent OrderGroup for the shared identity fields
    since post-refactor the Order row's copies are throwaway; falls back
    to Order columns for legacy rows that predate the group backfill.
    Insert-only. Caller owns the commit."""
    group = order.group
    src_name = (group.customer_name if group else None) or order.customer_name
    src_contact = (group.customer_phone if group else None) or order.customer_phone
    src_payment = (group.payment_phone if group else None) or order.payment_phone
    src_page_id = (group.page_id if group else None) or order.page_id
    src_psid = (group.psid if group else None) or order.psid

    if not all([src_name, src_contact, src_payment]):
        return

    if get_for_psid(db, src_page_id, src_psid) is not None:
        return

    def _addr(field: str) -> Optional[str]:
        if group is not None and getattr(group, field, None) is not None:
            return getattr(group, field)
        return getattr(order, field, None)

    db.add(models.CustomerCheckoutInfo(
        page_id=src_page_id,
        psid=src_psid,
        order_id=order.id,
        customer_name=src_name,
        contact_phone=src_contact,
        payment_phone=src_payment,
        district=_addr("district"),
        upazila=_addr("upazila"),
        union_area=_addr("union_area"),
        post_code=_addr("post_code"),
        street_address=_addr("street_address"),
        landmark=_addr("landmark"),
    ))


def delete_by_order_id(db: Session, order_id: uuid.UUID) -> int:
    """Remove the customer_checkout_info row whose order_id == this order.
    Called by the owner "Delete Order" flow so that the customer identity
    row this specific order created is dropped alongside the order.
    Returning customers' prior rows (with a different order_id) are
    untouched. Caller owns the commit."""
    return db.query(models.CustomerCheckoutInfo).filter(
        models.CustomerCheckoutInfo.order_id == order_id,
    ).delete(synchronize_session=False)


def list_all(
    db: Session, page_id: Optional[uuid.UUID] = None,
) -> List[models.CustomerCheckoutInfo]:
    q = db.query(models.CustomerCheckoutInfo)
    if page_id is not None:
        q = q.filter(models.CustomerCheckoutInfo.page_id == page_id)
    return q.order_by(models.CustomerCheckoutInfo.updated_at.desc()).all()


def delete_by_id(db: Session, customer_id: uuid.UUID) -> bool:
    row = db.query(models.CustomerCheckoutInfo).filter(
        models.CustomerCheckoutInfo.id == customer_id,
    ).first()
    if row is None:
        return False
    db.delete(row)
    return True


def delete_all_for_page(db: Session, page_id: uuid.UUID) -> int:
    return db.query(models.CustomerCheckoutInfo).filter(
        models.CustomerCheckoutInfo.page_id == page_id,
    ).delete(synchronize_session=False)
