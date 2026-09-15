"""Repository for CustomerCheckoutInfo — the (page, psid) → saved
checkout-form fields table.

Written on order approval by `order_review.approve_for_page`; read when
building the payment form so returning customers don't retype their info.
One row per (page, psid); every approve UPSERTs so the latest approved
order's fields become the current pre-fill values.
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
    if they've never had an order approved yet."""
    return (
        db.query(models.CustomerCheckoutInfo)
        .filter(
            models.CustomerCheckoutInfo.page_id == page_id,
            models.CustomerCheckoutInfo.psid == psid,
        )
        .first()
    )


def upsert_from_order(db: Session, order: models.Order) -> None:
    """Save (or refresh) the customer's checkout details from an approved
    order. Skips silently if any required field is missing on the order —
    corrupt data must not pollute the pre-fill table. Caller is responsible
    for the db.commit() (piggybacks on the approve commit)."""
    if not all([
        order.customer_name,
        order.customer_phone,
        order.payment_phone,
    ]):
        return

    row = get_for_psid(db, order.page_id, order.psid)
    if row is None:
        db.add(models.CustomerCheckoutInfo(
            page_id=order.page_id,
            psid=order.psid,
            customer_name=order.customer_name,
            phone=order.customer_phone,
            payment_phone=order.payment_phone,
            district=order.district,
            upazila=order.upazila,
            union_area=order.union_area,
            post_code=order.post_code,
            street_address=order.street_address,
            landmark=order.landmark,
        ))
    else:
        row.customer_name = order.customer_name
        row.phone = order.customer_phone
        row.payment_phone = order.payment_phone
        row.district = order.district
        row.upazila = order.upazila
        row.union_area = order.union_area
        row.post_code = order.post_code
        row.street_address = order.street_address
        row.landmark = order.landmark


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
