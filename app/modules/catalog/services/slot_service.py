"""Plan slots for a Page's products.

Variants are grouped first: a product with all its variants is one product and takes one slot. A product holds a
slot once it is sent for review (submitted, processing, live, failed); pending and rejected products hold none.

- Sending for review is the hard limit: the products sent never go over the slots bought.
- Uploading may go over the plan, so an owner whose file has misspelled names (one product read as two) can fix them
  on the panel. The products waiting are capped at the slots + PENDING_HEADROOM so a small plan cannot hold a huge list.
"""
from __future__ import annotations

import uuid
from typing import Iterable

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.modules.catalog.services import product_service

PENDING_HEADROOM = 50


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def purchased_slots(db: Session, page_id: uuid.UUID) -> int:
    """The plan's product slots; 402 when the Page has no plan."""
    from app.modules.billing.services import page_account_service   # noqa: PLC0415 — billing imports catalog
    acc = page_account_service.get_for_page(db, page_id)
    if acc is None or acc.product_slots_purchased <= 0:
        raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED,
                            detail="No active subscription. Ask admin to attach a plan before uploading products.")
    return acc.product_slots_purchased


def slot_key(product: models.Product) -> str:
    return product.group_key or str(product.id)


def check_room_to_add(db: Session, page_id: uuid.UUID, new_products: int) -> None:
    """Refuse an upload that would put more than slots + PENDING_HEADROOM products on the list."""
    purchased = purchased_slots(db, page_id)
    if new_products <= 0:
        return
    listed = product_service.count_listed_products(db, page_id)
    limit = purchased + PENDING_HEADROOM
    if listed + new_products > limit:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(f"Too many products: your plan has {_plural(purchased, 'product slot')} and the list can hold "
                    f"up to {limit} products while you fix names. You have {listed} and this upload adds "
                    f"{new_products}. Delete products you do not need, or use the exact same product name for "
                    f"every variant of a product."),
        )


def check_can_submit(db: Session, page_id: uuid.UUID, products: Iterable[models.Product]) -> None:
    """Refuse sending these products for review when their product groups do not fit in the free slots.
    A variant of a product that already holds a slot needs no new one."""
    purchased = purchased_slots(db, page_id)
    keys = {slot_key(p) for p in products}
    needed = len(keys - product_service.slot_holding_keys(db, page_id, keys))
    if needed == 0:
        return
    used = product_service.count_slot_occupying_products(db, page_id)
    free = max(0, purchased - used)
    if needed > free:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(f"Not enough product slots: your plan has {_plural(purchased, 'slot')}, {used} in use and "
                    f"{free} free. These products need {needed}. Send fewer products, give every variant of a "
                    f"product the exact same name so they count as one, or ask for a bigger plan."),
        )
