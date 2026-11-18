"""Repository layer for OrderGroups and their Order sections. Customer-side
lookups all resolve to a group (by code, phone, txn, or recency); the
page-owner side reaches through Order → OrderGroup as needed."""
from __future__ import annotations

import uuid
from typing import Iterable, Optional
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models


def similarity_score(db: Session, product_name: str, normalized: str) -> Optional[float]:
    return db.query(func.similarity(product_name, normalized)).scalar()


def get_order_by_id(db: Session, order_id: uuid.UUID) -> Optional[models.Order]:
    return db.query(models.Order).filter(models.Order.id == order_id).first()


def list_order_ids_for_psid(db: Session, page_id: uuid.UUID, psid: str) -> list[uuid.UUID]:
    """Every order section belonging to the customer's order groups."""
    rows = (
        db.query(models.Order.id)
        .join(models.OrderGroup, models.Order.group_id == models.OrderGroup.id)
        .filter(models.OrderGroup.page_id == page_id, models.OrderGroup.psid == psid)
        .all()
    )
    return [r[0] for r in rows]


def delete_empty_groups_for_psid(db: Session, page_id: uuid.UUID, psid: str) -> int:
    """Remove order groups for the customer that have no sections left."""
    groups = (
        db.query(models.OrderGroup)
        .filter(models.OrderGroup.page_id == page_id, models.OrderGroup.psid == psid)
        .all()
    )
    removed = 0
    for g in groups:
        if not g.sections:
            db.delete(g)
            removed += 1
    return removed


def find_group_by_code_for_psid(
    db: Session, page_id: uuid.UUID, psid: str, code: str,
) -> Optional[models.OrderGroup]:
    """Resolve an 11-digit Luhn code to its OrderGroup, scoped to
    (page, psid) so a caller guessing someone else's code gets None."""
    needle = (code or "").strip()
    if not needle:
        return None
    return (
        db.query(models.OrderGroup)
        .filter(
            models.OrderGroup.page_id == page_id,
            models.OrderGroup.psid == psid,
            models.OrderGroup.order_code == needle,
        )
        .first()
    )


def find_group_by_code_or_phone(
    db: Session, page_id: uuid.UUID, psid: str, token: str,
) -> Optional[models.OrderGroup]:
    """Match `token` against order_code / customer_phone / payment_phone
    on the group. Most recent match wins."""
    needle = (token or "").strip()
    if not needle:
        return None
    return (
        db.query(models.OrderGroup)
        .filter(
            models.OrderGroup.page_id == page_id,
            models.OrderGroup.psid == psid,
            (models.OrderGroup.order_code == needle)
            | (models.OrderGroup.customer_phone == needle)
            | (models.OrderGroup.payment_phone == needle),
        )
        .order_by(models.OrderGroup.created_at.desc())
        .first()
    )


def find_recent_group_by_psid(
    db: Session, page_id: uuid.UUID, psid: str,
) -> Optional[models.OrderGroup]:
    """Most recent OrderGroup for this customer on this page."""
    return (
        db.query(models.OrderGroup)
        .filter(
            models.OrderGroup.page_id == page_id,
            models.OrderGroup.psid == psid,
        )
        .order_by(models.OrderGroup.created_at.desc())
        .first()
    )


def find_group_by_txn(
    db: Session, page_id: uuid.UUID, psid: str, transaction_id: str,
) -> Optional[models.OrderGroup]:
    """Existing OrderGroup for the (page, customer, txn) triple. Duplicate
    form replies resolve to the same group instead of racing the unique
    constraint."""
    return (
        db.query(models.OrderGroup)
        .filter(
            models.OrderGroup.page_id == page_id,
            models.OrderGroup.psid == psid,
            models.OrderGroup.transaction_id == transaction_id,
        )
        .first()
    )


def find_group_awaiting_payment_correction(
    db: Session, page_id: uuid.UUID, psid: str,
) -> Optional[models.OrderGroup]:
    """The customer's newest order group that has a section waiting for a corrected payment."""
    return (
        db.query(models.OrderGroup)
        .join(models.Order, models.Order.group_id == models.OrderGroup.id)
        .filter(
            models.OrderGroup.page_id == page_id,
            models.OrderGroup.psid == psid,
            models.Order.status == "awaiting_payment_correction",
        )
        .order_by(models.OrderGroup.created_at.desc())
        .first()
    )


def txn_used_by_other(
    db: Session, page_id: uuid.UUID, psid: str, transaction_id: str,
) -> bool:
    """True if another customer of this page already used the transaction id."""
    return (
        db.query(models.OrderGroup.id)
        .filter(
            models.OrderGroup.page_id == page_id,
            models.OrderGroup.psid != psid,
            func.lower(models.OrderGroup.transaction_id) == transaction_id.lower(),
        )
        .first()
        is not None
    )


def _primary_section(group: Optional[models.OrderGroup]) -> Optional[models.Order]:
    """Pick the section a customer's status-lookup should surface: the
    `normal` section if present, otherwise the `preorder` section."""
    if group is None or not group.sections:
        return None
    for sec in group.sections:
        if sec.section == "normal":
            return sec
    return group.sections[0]


def find_section_by_code_or_phone(
    db: Session, page_id: uuid.UUID, psid: str, token: str,
) -> Optional[models.Order]:
    """Same lookup as find_group_by_code_or_phone but returns the primary
    section directly — used by the customer-side status-lookup reply
    which quotes items and total from one section."""
    return _primary_section(find_group_by_code_or_phone(db, page_id, psid, token))


def find_recent_section_by_psid(
    db: Session, page_id: uuid.UUID, psid: str,
) -> Optional[models.Order]:
    """Primary section of the customer's most recent OrderGroup on this
    page, or None if they've never checked out."""
    return _primary_section(find_recent_group_by_psid(db, page_id, psid))


def get_section_by_status_for_group(
    db: Session, group_id: uuid.UUID, statuses: Iterable[str],
) -> Optional[models.Order]:
    """First section under the given group matching any of `statuses`."""
    return (
        db.query(models.Order)
        .filter(
            models.Order.group_id == group_id,
            models.Order.status.in_(list(statuses)),
        )
        .first()
    )


def find_test_group_by_code(db: Session, page_id: uuid.UUID, code: str, psid_like: str) -> Optional[models.OrderGroup]:
    """The order with this code on this Page, only if it belongs to a customer matching
    `psid_like` (the Bot Tester's `test-%`) — so a real customer's order is never found."""
    return (
        db.query(models.OrderGroup)
        .filter(models.OrderGroup.page_id == page_id, models.OrderGroup.order_code == (code or "").strip(),
                models.OrderGroup.psid.like(psid_like))
        .first()
    )


def list_groups_by_psid_like(db: Session, psid_like: str, created_before=None,
                             exact: bool = False) -> list[models.OrderGroup]:
    """Order groups of customers whose psid matches `psid_like` (the Bot Tester's `test-%`),
    or equals it when `exact`."""
    col = models.OrderGroup.psid
    q = db.query(models.OrderGroup).filter(col == psid_like if exact else col.like(psid_like))
    if created_before is not None:
        q = q.filter(models.OrderGroup.created_at < created_before)
    return q.all()


TEST_PSID_LIKE = "test-%"      # the Bot Tester's customers: their orders never leave for a sheet


def page_ids_with_orders(db: Session) -> list[uuid.UUID]:
    """Pages that have real (non-test) orders in the system."""
    rows = (db.query(models.OrderGroup.page_id)
            .filter(~models.OrderGroup.psid.like(TEST_PSID_LIKE)).distinct().all())
    return [r[0] for r in rows]


def groups_for_page(db: Session, page_id: uuid.UUID) -> list[models.OrderGroup]:
    """Every real order of the Page with its sections and items, oldest first."""
    from sqlalchemy.orm import selectinload
    return (db.query(models.OrderGroup)
            .options(selectinload(models.OrderGroup.sections).selectinload(models.Order.items))
            .filter(models.OrderGroup.page_id == page_id, ~models.OrderGroup.psid.like(TEST_PSID_LIKE))
            .order_by(models.OrderGroup.created_at.asc()).all())


def groups_without_saved_customer(db: Session) -> list[models.OrderGroup]:
    """Real orders whose customer has not reached the super admin's Customers sheet yet, oldest first."""
    return (db.query(models.OrderGroup)
            .filter(models.OrderGroup.customer_saved_at.is_(None), ~models.OrderGroup.psid.like(TEST_PSID_LIKE))
            .order_by(models.OrderGroup.created_at.asc()).all())


def mark_customers_saved(db: Session, group_ids: list[uuid.UUID], when) -> None:
    if group_ids:
        (db.query(models.OrderGroup).filter(models.OrderGroup.id.in_(group_ids))
         .update({models.OrderGroup.customer_saved_at: when}, synchronize_session=False))


def phones_for_psid(db: Session, page_id: uuid.UUID, psid: str) -> list[str]:
    rows = (db.query(models.OrderGroup.customer_phone)
            .filter(models.OrderGroup.page_id == page_id, models.OrderGroup.psid == psid,
                    models.OrderGroup.customer_phone.isnot(None)).distinct().all())
    return [r[0] for r in rows]


def existing_codes(db: Session, page_id: uuid.UUID, codes: Iterable[str]) -> set[str]:
    codes = [c for c in codes if c]
    if not codes:
        return set()
    rows = (db.query(models.OrderGroup.order_code)
            .filter(models.OrderGroup.page_id == page_id, models.OrderGroup.order_code.in_(codes)).all())
    return {r[0] for r in rows}


def add(db: Session, row) -> None:
    db.add(row)


def count_sections(db: Session, group_id: uuid.UUID) -> int:
    """How many order sections (normal / preorder) an order group still has."""
    return db.query(models.Order).filter(models.Order.group_id == group_id).count()


def count_for_page(db: Session, page_id: uuid.UUID) -> int:
    return db.query(models.Order).filter(models.Order.page_id == page_id).count()


def status_counts_for_page(db: Session, page_id: uuid.UUID) -> dict:
    """{order status: how many} for one page."""
    from sqlalchemy import func
    rows = (db.query(models.Order.status, func.count(models.Order.id))
            .filter(models.Order.page_id == page_id).group_by(models.Order.status).all())
    return {status: cnt for status, cnt in rows}
