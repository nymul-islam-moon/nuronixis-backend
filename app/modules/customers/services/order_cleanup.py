"""Removing whole orders from the system.

Real orders leave through the daily order export (order_sheet_export): to the owner's Google Sheet,
then deleted here. The Bot Tester's orders (psid `test-%`) never go to a sheet; they are removed by
the tester purge. Either way, stock a section still reserves is given back first.
"""
from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from app.integrations import order_lookup_cache
from app.modules.customers.repositories import orders_repo
from app.modules.customers.services import order_review

logger = logging.getLogger(__name__)


def delete_groups(db: Session, groups) -> dict:
    """Delete order groups one transaction each, giving back the stock their sections still reserve.
    A bad row cannot block the rest."""
    deleted = released_units = failed = 0
    for group in groups:
        page_id, psid = group.page_id, group.psid
        try:
            units = sum(order_review.release_stock(db, section) for section in group.sections)
            db.delete(group)
            db.commit()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            failed += 1
            logger.error("[ORDER CLEANUP] failed for group %s: %s", group.id, exc)
            continue
        deleted += 1
        released_units += units
        try:
            order_lookup_cache.invalidate_for_psid(page_id, psid)
        except Exception:  # noqa: BLE001 — cache is best-effort
            pass
    return {"deleted": deleted, "released_units": released_units, "failed": failed}


def find_test_order(db: Session, page_id, code: str, psid_like: str):
    """A test customer's order by its code (never a real customer's)."""
    return orders_repo.find_test_group_by_code(db, page_id, code, psid_like)


def delete_test_orders(db: Session, psid_like: str, created_before=None, exact: bool = False) -> dict:
    """Remove the Bot Tester's orders (psid `test-%`), giving back the stock they
    reserved. `created_before=None` removes all of them (Delete all test data)."""
    return delete_groups(db, orders_repo.list_groups_by_psid_like(db, psid_like, created_before, exact))


def oldest_test_order_at(db: Session, psid_like: str):
    """When the oldest Bot Tester order was created (None when there is none)."""
    return orders_repo.oldest_group_created_like(db, psid_like)
