"""Stock / availability logic for the messenger bot and admin panel.

Two responsibilities:
- classify a product's availability from the owner's selling switch, its
  quantity and the page's backorder flag, so callers don't repeat that logic.
- fan-out the back-in-stock message when a product becomes orderable again
  (restocked from 0, or continued from hold with stock): every PSID in the
  stock_requests row for that product gets a message, then the row is resolved.
"""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app import models
from app.constants import SaleStatus
from app.integrations.meta_graph import MetaTokenError, describe_token_error, send_text_from_page
from app.modules.bot.messages import msg
from app.modules.catalog.repositories import stock_request_repo
import logging

logger = logging.getLogger(__name__)


def classify_availability(product: models.Product, backorder_on: bool) -> str:
    """Return one of 'hold' | 'out_of_stock' | 'preorder' | 'in_stock'.

    Hold wins over everything (hidden whatever the stock or backorder).
    Otherwise stock == 0 means preorder when the page takes backorders and
    stock out when it doesn't.
    """
    if getattr(product, "sale_status", SaleStatus.CONTINUE) == SaleStatus.HOLD:
        return "hold"
    if int(product.stock or 0) <= 0:
        return "preorder" if backorder_on else "out_of_stock"
    return "in_stock"


def is_orderable(product: models.Product, backorder_on: bool) -> bool:
    return classify_availability(product, backorder_on) in ("in_stock", "preorder")


def out_of_stock_reply() -> str:
    return msg.get("stock.out_of_stock_generic")


def record_ask(
    db: Session, page_id: uuid.UUID, product_id: uuid.UUID, psid: str
) -> None:
    """Append this customer to the waiting list for a product they asked
    about while it was unavailable. Deduped per PSID."""
    stock_request_repo.upsert_waiter(db, page_id, product_id, psid)


def notify_if_back_in_stock(
    db: Session,
    page: models.Page,
    product: models.Product,
) -> int:
    """Called after the owner restocks a product or continues it from hold.
    When it is now on sale with stock > 0, sends the back-in-stock message to
    every PSID that was waiting, marks the row resolved, prunes old resolved
    rows to the retention cap. Returns 0 (and keeps the list) otherwise.

    Meta only allows a free-form message within 24 h of the customer's last
    message, and no message tag covers a restock alert, so customers outside
    that window are skipped rather than sent a message Meta would reject
    (repeated policy violations can get the page restricted).

    Returns the number of customers notified (skipped ones are logged). Safe
    no-op when there's no pending row for the product.
    """
    from app.modules.bot.services import intent

    if classify_availability(product, backorder_on=False) != "in_stock":
        return 0
    row = stock_request_repo.get_by_page_product(db, page.id, product.id)
    if row is None or row.status != "pending":
        return 0

    notified = 0
    skipped = 0
    for psid in list(row.waiting_psids or []):
        if not intent.is_within_24h_window(db, psid, page.id):
            skipped += 1
            continue
        body = msg.get("stock.restock_notify", product=product.product_name or "")
        try:
            send_text_from_page(
                page.meta_page_id, page.meta_page_access_token, psid, body,
            )
            notified += 1
        except MetaTokenError as exc:
            from app.modules.pages.services import page_service
            page_service.mark_meta_disconnected(page.meta_page_id, describe_token_error(exc.code, exc.subcode))
            return notified  # token is dead; keep the waiting list for after reconnect
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[stock_service] notify failed psid={psid}: {exc}")

    if skipped:
        logger.warning(f"[stock_service] product={product.id} skipped "
              f"{skipped} customer(s) outside Meta's 24h window")
    stock_request_repo.mark_resolved(db, row)
    stock_request_repo.prune_resolved(db, page.id)
    return notified


def remove_waiting_customer(db: Session, page_id, psid: str) -> int:
    """Take a customer off every back-in-stock waiting list. Caller commits."""
    return stock_request_repo.remove_psid(db, page_id, psid)
