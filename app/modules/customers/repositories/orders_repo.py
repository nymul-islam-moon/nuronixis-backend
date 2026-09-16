"""S8.C6 — repository layer for orders. Cart / CartItem helpers removed;
orders now key on (page_id, psid) directly since CustomerProfile is gone."""
from __future__ import annotations

import uuid
from typing import Iterable, Optional
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models


def similarity_score(db: Session, product_name: str, normalized: str) -> Optional[float]:
    """pg_trgm similarity score between two strings, evaluated in the DB."""
    return db.query(func.similarity(product_name, normalized)).scalar()


def get_order_by_id(db: Session, order_id: uuid.UUID) -> Optional[models.Order]:
    return db.query(models.Order).filter(models.Order.id == order_id).first()


def find_group_by_code_for_psid(
    db: Session, page_id: uuid.UUID, psid: str, code: str,
) -> Optional[models.OrderGroup]:
    """Resolve a customer's 11-digit code (Luhn) to their OrderGroup.
    Scoped to (page, psid) so a caller who guesses another customer's
    code gets None back. The group carries both the normal and preorder
    sections underneath — callers pick which one to display."""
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
    """C1 — unified 11-digit lookup at the group level. Matches `token`
    against order_code, customer_phone, and payment_phone on the group.
    Returns the most recent match when multiple would match."""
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
    """Return the customer's most recent OrderGroup on this page. Used when
    a customer asks about their order status without giving a code."""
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
    """Look up an existing OrderGroup for a (page, customer, txn) triple.
    Duplicate form replies resolve to the same group instead of racing
    the unique constraint."""
    return (
        db.query(models.OrderGroup)
        .filter(
            models.OrderGroup.page_id == page_id,
            models.OrderGroup.psid == psid,
            models.OrderGroup.transaction_id == transaction_id,
        )
        .first()
    )


# ── Legacy Order-based lookups — thin shims onto the group finders so
# call sites don't break during the transition. They return the group's
# "primary" section (normal if present, else preorder) which historically
# played the role of the anchor row. Callers that need both sections
# should migrate to the *_group variants above.

def _primary_section(group: Optional[models.OrderGroup]) -> Optional[models.Order]:
    if group is None or not group.sections:
        return None
    for sec in group.sections:
        if sec.section == "normal":
            return sec
    return group.sections[0]


def find_by_code_for_psid(
    db: Session, page_id: uuid.UUID, psid: str, code: str,
) -> Optional[models.Order]:
    return _primary_section(find_group_by_code_for_psid(db, page_id, psid, code))


def find_by_code_or_phone(
    db: Session, page_id: uuid.UUID, psid: str, token: str,
) -> Optional[models.Order]:
    return _primary_section(find_group_by_code_or_phone(db, page_id, psid, token))


def find_recent_by_psid(
    db: Session, page_id: uuid.UUID, psid: str,
) -> Optional[models.Order]:
    return _primary_section(find_recent_group_by_psid(db, page_id, psid))


def find_by_txn(
    db: Session, page_id: uuid.UUID, psid: str, transaction_id: str,
) -> Optional[models.Order]:
    return _primary_section(find_group_by_txn(db, page_id, psid, transaction_id))


def get_order_by_status(
    db: Session, page_id: uuid.UUID, psid: str, statuses: Iterable[str]
) -> Optional[models.Order]:
    """First Order for this (page_id, psid) matching any of the given statuses."""
    return (
        db.query(models.Order)
        .filter(
            models.Order.page_id == page_id,
            models.Order.psid == psid,
            models.Order.status.in_(list(statuses)),
        )
        .first()
    )
