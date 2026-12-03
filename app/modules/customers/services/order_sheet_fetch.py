"""Fetch: the shop owner brings unconfirmed orders and preorders back from their Google Sheet.

- Reads the Unconfirmed and Preorders tabs, rebuilds those orders in the system and removes their rows from
  the sheet (they go back, with their new status, at the next export).
- Fetched orders hold no stock: approving one takes the stock at that moment (refused when there is not
  enough). The Meta 24-hour window is over for them, so approving or cancelling sends the customer nothing.
- The owner presses Sync (confirmed orders go to the sheet and leave the system, then this fetch). Each Page may sync `syncs_per_day` times
  a day (Bangladesh day, counted in Redis; a failed sync does not count). Only complete rows are fetched
  (their hidden data column is intact); others are skipped and counted. Fetched orders stay in the system for
  at least `fetched_hold_hours`, so a fetch just before the daily export is not sent straight back.
- A product deleted since the order went to the sheet is named in the result; such an order can be cancelled
  but not approved.
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models
from app.constants import OrderStatus
from app.core.http_errors import bad_request
from app.integrations import google_sheets as gs, scheduler_state
from app.modules.customers.repositories import orders_repo
from app.modules.customers.services import order_sheet_export as export
from app.modules.sheets.services import google_connect_service as connect, sheet_layout as L

logger = logging.getLogger(__name__)


def _dt(v):
    try:
        return datetime.fromisoformat(v) if v else None
    except (TypeError, ValueError):
        return None


def _dec(v):
    return None if v is None or v == "" else Decimal(str(v))


def parse_rows(values_by_tab: dict, skipped: list | None = None) -> dict:
    """{order code: {"group": {...}, "sections": [(tab, row index, data)]}} from the sheet rows.
    Rows that are not complete (no readable data column) go to `skipped` as (tab, row index)."""
    out: dict = {}
    skipped = skipped if skipped is not None else []
    for tab, rows in values_by_tab.items():
        for i, row in enumerate(rows):
            if not any(str(c).strip() for c in row):
                continue                                          # an empty row
            try:
                data = json.loads(row[L.DATA_COL]) if len(row) > L.DATA_COL and row[L.DATA_COL] else None
            except ValueError:
                data = None
            code = ((data or {}).get("group") or {}).get("order_code")
            if not code or not data.get("section"):
                skipped.append((tab, i + 1))
                continue
            entry = out.setdefault(code, {"group": data["group"], "sections": []})
            entry["sections"].append((tab, i + 1, data))
    return out


def _build(db: Session, page_id: uuid.UUID, g: dict, sections: list, known_products: set,
           now: datetime) -> models.OrderGroup:
    group = models.OrderGroup(
        page_id=page_id, order_code=g.get("order_code"), psid=g.get("psid") or "unknown",
        customer_name=g.get("customer_name"), customer_phone=g.get("customer_phone"),
        district=g.get("district"), upazila=g.get("upazila"), union_area=g.get("union_area"),
        post_code=g.get("post_code"), street_address=g.get("street_address"), landmark=g.get("landmark"),
        subtotal=_dec(g.get("subtotal")), delivery_zone=g.get("delivery_zone"),
        delivery_charge=_dec(g.get("delivery_charge")), total_price=_dec(g.get("total_price")),
        transaction_id=g.get("transaction_id"), payment_phone=g.get("payment_phone"),
        payment_method=g.get("payment_method"), normal_confirmed_at=_dt(g.get("normal_confirmed_at")),
        created_at=_dt(g.get("created_at")) or now, from_sheet_at=now, customer_saved_at=now)
    seen = set()
    for _tab, _idx, data in sections:
        sec = data["section"]
        if sec.get("section") in seen:          # one part of each kind per order
            continue
        seen.add(sec.get("section"))
        status = OrderStatus.PREORDER if sec.get("status") == OrderStatus.PREORDER else OrderStatus.AWAITING_ADMIN_REVIEW
        order = models.Order(page_id=page_id, section=sec.get("section") or "normal", status=status,
                             total_price=_dec(sec.get("total_price")) or Decimal("0"),
                             delivery_charge=_dec(sec.get("delivery_charge")), admin_note=sec.get("admin_note"),
                             stock_held=False, created_at=_dt(sec.get("created_at")) or now)
        for it in data.get("items") or []:
            pid = it.get("product_id")
            order.items.append(models.OrderItem(
                product_id=uuid.UUID(pid) if pid and pid in known_products else None,
                product_name=it.get("product_name") or "—", price=_dec(it.get("price")) or Decimal("0"),
                quantity=int(it.get("quantity") or 1)))
        group.sections.append(order)
    return group


def fetch(db: Session, page: models.Page, options: dict) -> dict:
    link = connect.link_for_page(db, page.id)
    if link is None or not link.spreadsheet_id:
        raise bad_request("Connect your Google Sheet first.")
    now = datetime.utcnow()
    try:
        token = connect.token_for(db, link)
        tabs = gs.tab_ids(token, link.spreadsheet_id)
        present = tuple(t for t in L.FETCH_TABS if t in tabs)
        values = gs.batch_get(token, link.spreadsheet_id, [f"{t}!A2:{L.LAST_COL}" for t in present]) if present else []
    except gs.GoogleError as exc:
        raise bad_request(f"Could not read your Google Sheet: {exc}", 502)

    skipped: list = []
    found = parse_rows(dict(zip(present, values)), skipped)
    already = orders_repo.existing_codes(db, page.id, found.keys())
    from app.modules.catalog.services import product_service
    pids = {it.get("product_id") for e in found.values() for _t, _i, d in e["sections"] for it in d.get("items") or []}
    known = {str(p) for p in product_service.stock_by_ids(db, [uuid.UUID(p) for p in pids if p])}
    removed_products: set = set()

    fetched, parts, remove = 0, 0, {}
    for code, entry in found.items():
        rows = entry["sections"]
        if code not in already:
            try:
                with db.begin_nested():
                    group = _build(db, page.id, entry["group"], rows, known, now)
                    orders_repo.add(db, group)
                fetched += 1
                parts += len(group.sections)
                removed_products |= {i.product_name for sec in group.sections for i in sec.items if i.product_id is None}
            except IntegrityError:
                logger.warning("[ORDER FETCH] order %s could not be restored (duplicate)", code)
                continue
        for tab, idx, _d in rows:                 # in the system now (or already was): out of the sheet
            remove.setdefault(tab, []).append(idx)
    link.last_fetch_at = now
    db.commit()

    if remove:
        try:
            gs.batch_update(token, link.spreadsheet_id, export.delete_rows_requests(tabs, remove))
        except gs.GoogleError as exc:
            # The next export replaces these rows anyway (same order code and part).
            logger.warning("[ORDER FETCH] rows stayed in the sheet: %s", exc)
    return {"orders": fetched, "parts": parts, "skipped_rows": len(skipped),
            "removed_products": sorted(removed_products)}


def clear_confirmed(db: Session, page: models.Page) -> int:
    """Remove every row of the Confirmed tab (the owner keeps the sheet tidy; as often as they like).
    Returns how many rows were removed."""
    link = connect.link_for_page(db, page.id)
    if link is None or not link.spreadsheet_id:
        raise bad_request("Connect your Google Sheet first.")
    try:
        token = connect.token_for(db, link)
        tabs = gs.tab_ids(token, link.spreadsheet_id)
        if L.CONFIRMED not in tabs:
            return 0
        rows = gs.batch_get(token, link.spreadsheet_id, [f"{L.CONFIRMED}!A2:A"])[0]
        n = len(rows)
        if n:
            gs.batch_update(token, link.spreadsheet_id, [{"deleteDimension": {"range": {
                "sheetId": tabs[L.CONFIRMED], "dimension": "ROWS", "startIndex": 1, "endIndex": n + 1}}}])
        return n
    except gs.GoogleError as exc:
        raise bad_request(f"Could not clean your Google Sheet: {exc}", 502)


def _day_key(page: models.Page, now: datetime) -> str:
    return f"sheet-sync:{page.id}:{(now + export.BD_OFFSET).date().isoformat()}"


def syncs_today(page: models.Page) -> int:
    return scheduler_state.used(_day_key(page, datetime.utcnow()))


def sync(db: Session, page: models.Page, options: dict) -> dict:
    """One Sync: confirmed orders go to the sheet (their customers to the super admin's Customers sheet) and are removed from the system, then unconfirmed orders and preorders
    come back from it. Pending orders still in the system are not touched. Limited to options["syncs_per_day"] a day per Page; a sync that fails does not count."""
    limit = int(options.get("syncs_per_day", export.DEFAULTS["syncs_per_day"]))
    key = _day_key(page, datetime.utcnow())
    allowed, used = scheduler_state.take(key, limit, int(timedelta(hours=26).total_seconds()))
    if not allowed:
        raise bad_request(f"You can sync your Google Sheet {limit} time{'s' if limit != 1 else ''} a day. "
                          "Try again tomorrow.", 429)
    try:
        if connect.link_for_page(db, page.id) is None:
            raise bad_request("Connect your Google Sheet first.")
        sent = export.run(db, options, only_pages={page.id}, only_finished=True)
        if sent["failed_pages"]:
            raise bad_request("Could not save your orders to your Google Sheet. Try again in a moment.", 502)
        result = fetch(db, page, options)
        result["orders_sent"] = sent["orders_saved"]
        result["customers_saved"] = sent["customers_saved"]
    except Exception:
        scheduler_state.give_back(key)
        raise
    result["syncs_left"] = max(limit - used, 0)
    return result
