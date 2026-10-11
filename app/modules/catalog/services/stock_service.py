"""Stock / availability logic for the messenger bot and admin panel.

Two responsibilities:
- classify a product's live availability (looking at both the explicit
  `availability_state` column and the stock_management_enabled + stock
  fallback) so callers don't repeat that logic.
- fan-out notifications when the owner flips a product back to in_stock
  or marks it discontinued: every PSID in the stock_requests row for that
  product gets a message, then the row is resolved.
"""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app import models
from app.integrations.meta_graph import MetaTokenError, describe_token_error, send_text_from_page
from app.modules.bot.messages import msg
from app.modules.catalog.repositories import stock_request_repo


def classify_availability(product: models.Product, stock_mgmt_on: bool) -> str:
    """Return one of 'in_stock' | 'out_of_stock' | 'discontinued'.

    `availability_state` is authoritative when set. Stock=0 with
    stock_management_enabled acts as a belt-and-braces fallback so an owner
    who forgets to update the dropdown still gets safe behaviour.
    """
    state = getattr(product, "availability_state", "in_stock") or "in_stock"
    if state == "discontinued":
        return "discontinued"
    if state == "out_of_stock":
        return "out_of_stock"
    if stock_mgmt_on and (product.stock is None or int(product.stock) <= 0):
        return "out_of_stock"
    return "in_stock"


def out_of_stock_reply() -> str:
    return msg.get("stock.out_of_stock_generic")


def discontinued_reply(product_name: str) -> str:
    return msg.get("stock.discontinued", product=product_name)


def record_ask(
    db: Session, page_id: uuid.UUID, product_id: uuid.UUID, psid: str
) -> None:
    """Append this customer to the waiting list for a product they asked
    about while it was unavailable. Deduped per PSID."""
    stock_request_repo.upsert_waiter(db, page_id, product_id, psid)


def resolve_and_notify(
    db: Session,
    page: models.Page,
    product: models.Product,
    new_state: str,
) -> int:
    """Called when the owner flips a product to 'in_stock' or 'discontinued'.
    Sends the right message to every PSID that was waiting, marks the row
    resolved, prunes old resolved rows to the retention cap.

    Meta only allows a free-form message within 24 h of the customer's last
    message, and no message tag covers a restock alert, so customers outside
    that window are skipped rather than sent a message Meta would reject
    (repeated policy violations can get the page restricted).

    Returns the number of customers notified (skipped ones are logged). Safe
    no-op when there's no pending row for the product.
    """
    from app.modules.bot.services import intent

    if new_state not in ("in_stock", "discontinued"):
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
        if new_state == "discontinued":
            body = msg.get("stock.discontinued", product=product.product_name or "")
        else:
            body = msg.get(
                "stock.restock_notify", product=product.product_name or ""
            )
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
            print(f"[stock_service] notify failed psid={psid}: {exc}", flush=True)

    if skipped:
        print(f"[stock_service] product={product.id} skipped "
              f"{skipped} customer(s) outside Meta's 24h window", flush=True)
    stock_request_repo.mark_resolved(db, row)
    stock_request_repo.prune_resolved(db, page.id)
    return notified


def remove_waiting_customer(db: Session, page_id, psid: str) -> int:
    """Take a customer off every back-in-stock waiting list. Caller commits."""
    return stock_request_repo.remove_psid(db, page_id, psid)
