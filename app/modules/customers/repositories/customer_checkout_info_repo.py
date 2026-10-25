"""Repository for CustomerCheckoutInfo — the (page, psid) → saved
checkout-form fields table.

Written when the owner APPROVES an order (created or refreshed), never for
unapproved orders. Read on subsequent form builds so returning customers don't retype
name/phone/address. One row per (page, psid); a link to the Order
that created the row is preserved via `order_id` for admin traceability
and for owner-initiated delete semantics.
"""
from __future__ import annotations

import uuid
from datetime import datetime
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


def upsert_from_group(
    db: Session, group: models.OrderGroup, order_id: uuid.UUID,
) -> None:
    """Save the customer's details from an approved order: create the row, or
    refresh it so it always reflects the latest approved order. Caller owns
    the commit."""
    if not all([group.customer_name, group.customer_phone, group.payment_phone]):
        return
    values = dict(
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
        updated_at=datetime.utcnow(),
    )
    row = get_for_psid(db, group.page_id, group.psid)
    if row is None:
        db.add(models.CustomerCheckoutInfo(page_id=group.page_id, psid=group.psid, **values))
    else:
        for k, v in values.items():
            setattr(row, k, v)


def count_for_page(db: Session, page_id: uuid.UUID) -> int:
    return db.query(models.CustomerCheckoutInfo).filter(
        models.CustomerCheckoutInfo.page_id == page_id).count()


def trim_to(db: Session, page_id: uuid.UUID, keep: int) -> int:
    """Keep only the `keep` most recently updated rows of the page; delete the rest.
    Caller owns the commit."""
    C = models.CustomerCheckoutInfo
    stale = [r[0] for r in db.query(C.id).filter(C.page_id == page_id)
             .order_by(C.updated_at.desc()).offset(keep).all()]
    if not stale:
        return 0
    return db.query(C).filter(C.id.in_(stale)).delete(synchronize_session=False)


def get_for_page(db: Session, page_id: uuid.UUID, customer_id: uuid.UUID) -> Optional[models.CustomerCheckoutInfo]:
    return db.query(models.CustomerCheckoutInfo).filter(
        models.CustomerCheckoutInfo.id == customer_id,
        models.CustomerCheckoutInfo.page_id == page_id).first()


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
