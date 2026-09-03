"""S8.C6 — repository layer for orders. Cart / CartItem helpers removed;
orders now key on (page_id, psid) directly since CustomerProfile is gone."""
from __future__ import annotations

import uuid
from typing import Iterable, Optional
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models
from app.constants import OrderStatus


def similarity_score(db: Session, product_name: str, normalized: str) -> Optional[float]:
    """pg_trgm similarity score between two strings, evaluated in the DB."""
    return db.query(func.similarity(product_name, normalized)).scalar()


def get_active_draft_order(
    db: Session, page_id: uuid.UUID, psid: str
) -> Optional[models.Order]:
    """Return the most recent 'draft' Order for a customer, or None."""
    return (
        db.query(models.Order)
        .filter(
            models.Order.page_id == page_id,
            models.Order.psid == psid,
            models.Order.status == OrderStatus.DRAFT,
        )
        .order_by(models.Order.created_at.desc())
        .first()
    )


# ─── Admin queries (S8.M11) ────────────────────────────────────────────────

def list_awaiting_review(
    db: Session, page_id: Optional[uuid.UUID] = None,
    offset: int = 0, limit: int = 50,
) -> tuple[list[models.Order], int]:
    """S8.M11 — every order still in `awaiting_admin_review`, optionally
    filtered to a single page. Returns (rows, total_count)."""
    base = db.query(models.Order).filter(models.Order.status == OrderStatus.AWAITING_ADMIN_REVIEW)
    if page_id is not None:
        base = base.filter(models.Order.page_id == page_id)
    total = base.count()
    rows = (
        base.order_by(models.Order.created_at.asc())
        .offset(offset).limit(limit).all()
    )
    return rows, total


def get_order_by_id(db: Session, order_id: uuid.UUID) -> Optional[models.Order]:
    return db.query(models.Order).filter(models.Order.id == order_id).first()


def find_by_code_for_psid(
    db: Session, page_id: uuid.UUID, psid: str, code: str
) -> Optional[models.Order]:
    """Look up an order by its customer-facing order_code (11-digit Luhn).
    Scoped to (page, psid) so a caller who guesses another customer's code
    still gets None back."""
    needle = (code or "").strip()
    if not needle:
        return None
    return (
        db.query(models.Order)
        .filter(
            models.Order.page_id == page_id,
            models.Order.psid == psid,
            models.Order.order_code == needle,
        )
        .first()
    )


def find_by_code_or_phone(
    db: Session, page_id: uuid.UUID, psid: str, token: str
) -> Optional[models.Order]:
    """C1 — unified 11-digit lookup. Matches `token` against order_code,
    customer_phone, and payer_phone in a single query. Scoped to (page, psid)
    so a caller who guesses another customer's number still gets None.
    Returns the most recent matching order when multiple rows would match
    (e.g. a phone that placed several orders)."""
    needle = (token or "").strip()
    if not needle:
        return None
    return (
        db.query(models.Order)
        .filter(
            models.Order.page_id == page_id,
            models.Order.psid == psid,
            (models.Order.order_code == needle)
            | (models.Order.customer_phone == needle)
            | (models.Order.payer_phone == needle),
        )
        .order_by(models.Order.created_at.desc())
        .first()
    )


def find_recent_by_psid(
    db: Session, page_id: uuid.UUID, psid: str,
) -> Optional[models.Order]:
    """Return the customer's most recent non-draft order on this page.

    Used when a customer asks about their order status without giving an
    11-digit code (e.g. "amar order ta ki confirm hoyeche?"). Drafts are
    excluded — they're payment-form starts that never completed, not real
    orders, and telling a customer their draft is "under review" would be
    misleading."""
    return (
        db.query(models.Order)
        .filter(
            models.Order.page_id == page_id,
            models.Order.psid == psid,
            models.Order.status != OrderStatus.DRAFT,
        )
        .order_by(models.Order.created_at.desc())
        .first()
    )


def find_by_txn(
    db: Session, page_id: uuid.UUID, psid: str, transaction_id: str
) -> Optional[models.Order]:
    """S8.M1 — look up the existing Order for a (page, customer, txn)
    triple so a duplicate form reply resolves to the same row instead
    of hitting the unique constraint."""
    return (
        db.query(models.Order)
        .filter(
            models.Order.page_id == page_id,
            models.Order.psid == psid,
            models.Order.transaction_id == transaction_id,
        )
        .first()
    )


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
