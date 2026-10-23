"""24h auto-cleanup of orders.

Every OrderGroup carries a `cleanup_at` timestamp set at creation to
`now() + 24h`. The hourly sweep deletes any group past that time;
sections + order_items cascade via FK, and customer_checkout_info.order_id
auto-nulls via FK ON DELETE SET NULL so the customer identity survives.

Stock reserved by sections that were never approved (awaiting review or
awaiting payment correction) is returned before the group is deleted —
the same thing the owner's manual delete does. Confirmed sections already
turned their reservation into a sale, and preorder sections never held
stock, so neither releases anything.

Owner-initiated deletion (DELETE /orders/{id}) is a separate flow.
"""
from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from app.constants import OrderStatus
from app.integrations import order_lookup_cache
from app.modules.customers.repositories import orders_repo
from app.modules.customers.services import inventory

logger = logging.getLogger(__name__)

# Sections whose items still hold reserved stock.
_RESERVING_STATUSES = (
    OrderStatus.AWAITING_ADMIN_REVIEW,
    OrderStatus.AWAITING_PAYMENT_CORRECTION,
)


def _delete_groups(db: Session, groups) -> dict:
    """Delete order groups one transaction each, releasing the stock their
    unapproved sections still reserve. A bad row cannot block the rest."""
    deleted = 0
    released_units = 0
    failed = 0
    for group in groups:
        page_id, psid = group.page_id, group.psid
        try:
            group_units = 0
            for section in group.sections:
                if section.status not in _RESERVING_STATUSES:
                    continue
                for item in section.items:
                    if item.product_id is not None and item.quantity:
                        inventory.release_reserved(db, item.product_id, item.quantity)
                        group_units += int(item.quantity)
            db.delete(group)
            db.commit()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            failed += 1
            logger.error("[ORDER CLEANUP] failed for group %s: %s", group.id, exc)
            continue
        deleted += 1
        released_units += group_units
        try:
            order_lookup_cache.invalidate_for_psid(page_id, psid)
        except Exception:  # noqa: BLE001 — cache is best-effort
            pass
    return {"deleted": deleted, "released_units": released_units, "failed": failed}


def sweep_cleanup_orders(db: Session) -> dict:
    """Delete every OrderGroup whose cleanup_at has passed, releasing any
    stock it still reserves. One transaction per group so a bad row can't
    block the rest. Commits before returning."""
    return _delete_groups(db, orders_repo.list_expired_groups(db))


def find_test_order(db: Session, page_id, code: str, psid_like: str):
    """A test customer's order by its code (never a real customer's)."""
    return orders_repo.find_test_group_by_code(db, page_id, code, psid_like)


def delete_test_orders(db: Session, psid_like: str, created_before=None, exact: bool = False) -> dict:
    """Remove the Bot Tester's orders (psid `test-%`), giving back the stock they
    reserved. `created_before=None` removes all of them (Delete all test data)."""
    return _delete_groups(db, orders_repo.list_groups_by_psid_like(db, psid_like, created_before, exact))
