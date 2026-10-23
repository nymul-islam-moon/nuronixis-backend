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


def insert_if_absent_from_group(
    db: Session, group: models.OrderGroup, order_id: uuid.UUID,
) -> None:
    """Insert a customer_checkout_info row from `group` iff none exists
    yet for (page_id, psid). `order_id` links back to the section that
    triggered the insert so owner-initiated delete on that section
    also drops this row. Caller owns the commit."""
    if not all([group.customer_name, group.customer_phone, group.payment_phone]):
        return
    if get_for_psid(db, group.page_id, group.psid) is not None:
        return
    db.add(models.CustomerCheckoutInfo(
        page_id=group.page_id,
        psid=group.psid,
        order_id=order_id,
        customer_name=group.customer_name,
        contact_phone=group.customer_phone,
        payment_phone=group.payment_phone,
        district=group.district,
        upazila=group.upazila,
        union_area=group.union_area,
        post_code=group.post_code,
        street_address=group.street_address,
        landmark=group.landmark,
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


def delete_for_psid(db: Session, page_id: uuid.UUID, psid: str) -> int:
    return (
        db.query(models.CustomerCheckoutInfo)
        .filter(models.CustomerCheckoutInfo.page_id == page_id,
                models.CustomerCheckoutInfo.psid == psid)
        .delete(synchronize_session=False)
    )


def delete_by_psid_like(db: Session, psid_like: str) -> int:
    """Delete saved checkout rows whose psid matches a LIKE pattern (Bot Tester
    customers). Caller commits."""
    return (
        db.query(models.CustomerCheckoutInfo)
        .filter(models.CustomerCheckoutInfo.psid.like(psid_like))
        .delete(synchronize_session=False)
    )
