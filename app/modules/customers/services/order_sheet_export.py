"""The daily order export: every order leaves the system for Google Sheets.

Run by the "Order export" scheduled job (Console → System → Schedulers) at its daily time:

1. Customers sheet (super admin): each order's customer (name, phone, address, Page) is added once.
2. For every Page with orders:
   - Sheet connected: every order part (confirmed, unconfirmed, preorder, cancelled) is written to its tab in
     the owner's "<Page>_order_records" in one batch, then deleted from the system. Stock still reserved by a
     part that was never approved goes back. Orders the owner fetched back from the sheet stay until their
     hold time has passed (unless the owner has confirmed them), so a fetch right before the run is not lost.
   - No sheet (or the sheet failed): orders stay until they are `keep_unconnected_days` old, then are deleted.

Google gets one call per sheet (plus one read), never one per order. The Meta 24-hour reply window is why
orders do not wait longer in the system: after it the Page cannot message the customer anyway.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from app import models
from app.constants import OrderStatus
from app.integrations import google_sheets as gs
from app.modules.customers.repositories import orders_repo
from app.modules.customers.services import order_cleanup, orders
from app.modules.sheets.services import google_connect_service as connect, sheet_layout as L

logger = logging.getLogger(__name__)

BD_OFFSET = timedelta(hours=6)            # Bangladesh time, no daylight saving
DEFAULTS = {"keep_unconnected_days": 2, "fetched_hold_hours": 24, "syncs_per_day": 3}

STATUS_LABEL = {
    OrderStatus.AWAITING_ADMIN_REVIEW: "Waiting for approval",
    OrderStatus.AWAITING_PAYMENT_CORRECTION: "Payment fix requested",
    OrderStatus.PREORDER: "Pre-order (waiting for stock)",
    OrderStatus.CONFIRMED: "Confirmed",
    OrderStatus.CANCELLED: "Cancelled",
}
FINISHED = (OrderStatus.CONFIRMED,)       # what the owner's Sync sends: confirmed orders only
PART_LABEL = {"normal": "Ready to ship", "preorder": "Pre-order"}


def _held(g: models.OrderGroup, hold_since: datetime) -> bool:
    """An order fetched back from the sheet stays for the hold time, unless the owner has confirmed it: a
    confirmed order is done and goes back to the sheet (and out of the system) at the next Sync or export."""
    return bool(g.from_sheet_at and g.from_sheet_at > hold_since
                and not all(s.status in FINISHED for s in g.sections))


def tab_for(status: str) -> str:
    return {OrderStatus.CONFIRMED: L.CONFIRMED, OrderStatus.CANCELLED: L.CANCELLED,
            OrderStatus.PREORDER: L.PREORDERS}.get(status, L.UNCONFIRMED)


def bd_time(d: datetime | None) -> str:
    return (d + BD_OFFSET).strftime("%d %b %Y, %I:%M %p") if d else ""


def _num(v):
    return float(v) if isinstance(v, Decimal) else v


def _iso(d):
    return d.isoformat() if d else None


def address_of(group: models.OrderGroup) -> str:
    return orders.compose_address({k: getattr(group, k) for k in
                                   ("district", "upazila", "union_area", "post_code", "street_address", "landmark")})


_GROUP_FIELDS = ("order_code", "psid", "customer_name", "customer_phone", "district", "upazila", "union_area",
                 "post_code", "street_address", "landmark", "subtotal", "delivery_zone", "delivery_charge",
                 "total_price", "transaction_id", "payment_phone", "payment_method")


def section_data(group: models.OrderGroup, sec: models.Order) -> str:
    """Everything needed to bring this part back into the system (the hidden column)."""
    g = {k: _num(getattr(group, k)) for k in _GROUP_FIELDS}
    g.update(normal_confirmed_at=_iso(group.normal_confirmed_at), created_at=_iso(group.created_at))
    return json.dumps({
        "v": 1, "group": g,
        "section": {"section": sec.section, "status": sec.status, "total_price": _num(sec.total_price),
                    "delivery_charge": _num(sec.delivery_charge), "admin_note": sec.admin_note,
                    "created_at": _iso(sec.created_at)},
        "items": [{"product_id": str(i.product_id) if i.product_id else None, "product_name": i.product_name,
                   "price": _num(i.price), "quantity": i.quantity} for i in sec.items],
    }, ensure_ascii=False, default=str)


def _cell(v) -> dict:
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        return {"userEnteredValue": {"numberValue": float(v)}}
    return {"userEnteredValue": {"stringValue": "" if v is None else str(v)}}


def section_row(group: models.OrderGroup, sec: models.Order, codes: dict, now: datetime) -> list:
    def product_line(i):
        code = codes.get(str(i.product_id)) if i.product_id else None
        return f"{f'[P{code}] ' if code else ''}{i.product_name} × {i.quantity} · ৳{_num(i.price):g}"
    items_total = sum(_num(i.price) * int(i.quantity or 0) for i in sec.items)
    return [group.order_code or "", PART_LABEL.get(sec.section, sec.section), STATUS_LABEL.get(sec.status, sec.status),
            bd_time(group.created_at), group.customer_name or "", group.customer_phone or "", address_of(group),
            "\n".join(product_line(i) for i in sec.items), items_total, _num(sec.delivery_charge) or 0,
            _num(sec.total_price) or 0, group.payment_method or "", group.payment_phone or "",
            group.transaction_id or "", bd_time(now), section_data(group, sec)]


def _ensure_tabs(token: str, sheet_id: str) -> tuple[dict, list[dict]]:
    """({tab: sheetId}, styling requests for tabs not styled yet). A tab the owner deleted is made again."""
    info = gs.sheet_info(token, sheet_id)
    missing = [t for t in L.PAGE_TABS if t not in info]
    if missing:
        gs.batch_update(token, sheet_id, [{"addSheet": {"properties": {"title": t}}} for t in missing])
        info = gs.sheet_info(token, sheet_id)
        header = {"values": [_cell(h) for h in L.PAGE_HEADER]}
        gs.batch_update(token, sheet_id, [
            {"appendCells": {"sheetId": info[t]["id"], "fields": "userEnteredValue", "rows": [header]}}
            for t in missing])
    return {t: v["id"] for t, v in info.items()}, L.style_unstyled(info, L.PAGE_TABS)


def existing_rows(token: str, sheet_id: str, tabs: tuple) -> dict:
    """{tab: [(row index, order code, part label)]} for rows below the header."""
    values = gs.batch_get(token, sheet_id, [f"{t}!A2:B" for t in tabs])
    out = {}
    for t, rows in zip(tabs, values):
        out[t] = [(i + 1, (r[0] if r else ""), (r[1] if len(r) > 1 else "")) for i, r in enumerate(rows)]
    return out


def delete_rows_requests(tab_ids: dict, rows_by_tab: dict) -> list[dict]:
    """deleteDimension requests, bottom row first so the indexes stay right."""
    reqs = []
    for tab, idxs in rows_by_tab.items():
        for idx in sorted(set(idxs), reverse=True):
            reqs.append({"deleteDimension": {"range": {"sheetId": tab_ids[tab], "dimension": "ROWS",
                                                       "startIndex": idx, "endIndex": idx + 1}}})
    return reqs


def write_page(db: Session, link, groups: list[models.OrderGroup], now: datetime) -> int:
    """Write these orders to the owner's sheet in one batch. Rows of the same order part already in the sheet
    (a fetched order going back) are replaced. Returns how many rows were written."""
    from app.modules.catalog.services import variant_service
    token = connect.token_for(db, link)
    tabs, styling = _ensure_tabs(token, link.spreadsheet_id)
    codes = variant_service.codes_for_products(
        db, link.page_id, {i.product_id for g in groups for s in g.sections for i in s.items if i.product_id})
    by_tab: dict[str, list] = {}
    keys = set()
    for g in groups:
        for s in g.sections:
            by_tab.setdefault(tab_for(s.status), []).append(section_row(g, s, codes, now))
            keys.add((g.order_code or "", PART_LABEL.get(s.section, s.section)))
    if not by_tab:
        return 0
    old = existing_rows(token, link.spreadsheet_id, L.PAGE_TABS)
    stale = {t: [i for i, code, part in rows if (code, part) in keys] for t, rows in old.items()}
    _style(token, link.spreadsheet_id, styling)
    requests = delete_rows_requests(tabs, stale)
    for tab, rows in by_tab.items():
        requests.append({"appendCells": {"sheetId": tabs[tab], "fields": "userEnteredValue",
                                         "rows": [{"values": [_cell(v) for v in row]} for row in rows]}})
    gs.batch_update(token, link.spreadsheet_id, requests)
    return sum(len(r) for r in by_tab.values())


# ── Customers sheet (super admin) ─────────────────────────────────────────────────────

def phone_key(phone: str | None) -> str:
    """A phone number as one key: digits only, Bangladesh numbers as 01XXXXXXXXX."""
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if digits.startswith("880"):
        digits = "0" + digits[3:]
    return digits[-11:] if len(digits) >= 11 else digits


def _row_request(sheet_id: int, row_index: int, values: list) -> dict:
    return {"updateCells": {"start": {"sheetId": sheet_id, "rowIndex": row_index, "columnIndex": 0},
                            "rows": [{"values": [_cell(v) for v in values]}], "fields": "userEnteredValue"}}


def merge_customers(sheet_rows: list[list], header: list, groups: list, names: dict) -> tuple[list, set, bool]:
    """Fold the orders' customers into the sheet rows, one row per phone (the latest order wins).
    Returns (rows, indexes of changed rows, whether the whole tab must be rewritten: an old layout)."""
    rewrite = header != L.ADMIN_HEADER
    if rewrite:                           # older sheets had Date ... Order code, Customer ID: keep 5 columns
        pos = {name: header.index(name) for name in ("Page", "Customer", "Phone", "Address") if name in header}
        sheet_rows = [[(r[0] if r else "")] +
                      [(r[pos[n]] if n in pos and len(r) > pos[n] else "") for n in ("Page", "Customer", "Phone", "Address")]
                      for r in sheet_rows]
        merged, seen = [], {}
        for r in sheet_rows:              # an old sheet could hold a phone twice: the lower (newer) row wins
            k = phone_key(r[L.ADMIN_PHONE_COL])
            if k and k in seen:
                merged[seen[k]] = r
            else:
                if k:
                    seen[k] = len(merged)
                merged.append(r)
        sheet_rows = merged
    rows = [list(r) + [""] * (len(L.ADMIN_HEADER) - len(r)) for r in sheet_rows]
    index = {phone_key(r[L.ADMIN_PHONE_COL]): i for i, r in enumerate(rows) if phone_key(r[L.ADMIN_PHONE_COL])}
    changed = set()
    for g in groups:                      # oldest first, so the latest order's details stay
        key = phone_key(g.customer_phone)
        if not key:
            continue
        new = [bd_time(g.created_at), names.get(g.page_id) or "", g.customer_name or "", key, address_of(g)]
        if key in index:
            rows[index[key]] = new
            changed.add(index[key])
        else:
            index[key] = len(rows)
            rows.append(new)
            changed.add(len(rows) - 1)
    return rows, changed, rewrite


def save_customers(db: Session, now: datetime, only_ids: set | None = None) -> dict:
    """Save the customer of every order not saved yet (only those in only_ids when given): one row per phone
    number (same name, other phone = another customer), updated by a repeat order.
    {"connected", "saved", "error"} — saved = customers added or updated."""
    link = connect.admin_link(db)
    if link is None or not link.spreadsheet_id:
        return {"connected": False, "saved": 0, "error": None}
    groups = orders_repo.groups_without_saved_customer(db)
    if only_ids is not None:
        groups = [g for g in groups if g.id in only_ids]
    if not groups:
        return {"connected": True, "saved": 0, "error": None}
    from app.modules.pages.services import page_service
    names = page_service.names_by_id(db)
    try:
        token = connect.token_for(db, link)
        info = gs.sheet_info(token, link.spreadsheet_id)
        if L.CUSTOMERS not in info:
            gs.batch_update(token, link.spreadsheet_id, [{"addSheet": {"properties": {"title": L.CUSTOMERS}}}])
            info = gs.sheet_info(token, link.spreadsheet_id)
        sid = info[L.CUSTOMERS]["id"]
        values = gs.batch_get(token, link.spreadsheet_id, [f"{L.CUSTOMERS}!A1:Z"])[0]
        header, current = (values[0] if values else []), values[1:]
        rows, changed, rewrite = merge_customers(current, header, groups, names)
        if rewrite:
            requests = [{"updateCells": {"range": {"sheetId": sid}, "fields": "userEnteredValue"}},   # clear
                        _row_request(sid, 0, L.ADMIN_HEADER)]
            if len(header) > len(L.ADMIN_HEADER):                   # drop the old Order code / Customer ID columns
                requests.append({"deleteDimension": {"range": {"sheetId": sid, "dimension": "COLUMNS",
                                                               "startIndex": len(L.ADMIN_HEADER),
                                                               "endIndex": len(header)}}})
            requests += [_row_request(sid, i + 1, r) for i, r in enumerate(rows)]
        else:
            requests = [_row_request(sid, i + 1, rows[i]) for i in sorted(changed)]
        gs.batch_update(token, link.spreadsheet_id, requests)
        _style_customers(token, link.spreadsheet_id)
    except gs.GoogleError as exc:
        connect.record_error(db, link, str(exc))
        return {"connected": True, "saved": 0, "error": str(exc)}
    orders_repo.mark_customers_saved(db, [g.id for g in groups], now)
    link.last_export_at, link.last_error = now, None
    db.commit()
    return {"connected": True, "saved": len(changed), "error": None}


def _style(token: str, sheet_id: str, requests: list[dict]) -> None:
    """Colors are looks only: a styling error never stops orders from being saved."""
    try:
        gs.batch_update(token, sheet_id, requests)
    except gs.GoogleError as exc:
        logger.warning("[ORDER EXPORT] could not style the sheet: %s", exc)


def _style_customers(token: str, sheet_id: str) -> None:
    """Colors on the Customers tab, once (sheets made before styling existed get it at their next run)."""
    try:
        gs.batch_update(token, sheet_id, L.style_unstyled(gs.sheet_info(token, sheet_id), (L.CUSTOMERS,)))
    except gs.GoogleError as exc:      # looks only: the customers are already saved
        logger.warning("[ORDER EXPORT] could not style the Customers tab: %s", exc)


# ── The daily run ────────────────────────────────────────────────────────────────────

def _notify_failure(db: Session, page_id, message: str) -> None:
    from app.modules.admin.services import notification_service as ns
    from app.modules.pages.services import page_service
    page = page_service.get_page(db, page_id)
    if page is None:
        return
    notice = dict(kind="order_sheet_failed", category="orders", severity="warning", label="Google Sheet",
                  title="Orders could not be saved to your Google Sheet",
                  body=f"{message} They stay in the system and are tried again at the next run. "
                       "Reconnect Google Sheet on the Orders screen if this keeps happening.",
                  dedupe_key=f"order_sheet:{page_id}")
    ns.raise_notice(db, ns.page_owner(page_id), link="/shop/orders", page=page, **notice)
    ns.raise_notice(db, ns.ADMIN, link=f"/console/pages/{page_id}", page=page,
                    **{**notice, "title": f"{page.page_name or 'A Page'}: orders could not reach its Google Sheet"})


def _resolve_failure(db: Session, page_id) -> None:
    from app.modules.admin.services import notification_service as ns
    ns.resolve(db, ns.page_owner(page_id), f"order_sheet:{page_id}", "Saved at the next run")
    ns.resolve(db, ns.ADMIN, f"order_sheet:{page_id}", "Saved at the next run")


def run(db: Session, options: dict | None = None, now: datetime | None = None, only_pages=None,
        only_finished: bool = False) -> dict:
    """The whole export. only_pages limits it to some Pages (tests, the owner's Sync). only_finished sends only
    orders whose every part is confirmed (and only their customers go to the Customers sheet) and never deletes
    anything unsaved (the owner's Sync)."""
    opts = {**DEFAULTS, **(options or {})}
    now = now or datetime.utcnow()
    hold_since = now - timedelta(hours=int(opts["fetched_hold_hours"]))
    stale_before = now - timedelta(days=int(opts["keep_unconnected_days"]))

    page_ids = [p for p in orders_repo.page_ids_with_orders(db) if only_pages is None or p in only_pages]
    only_ids = None
    if only_finished:
        only_ids = {g.id for p in page_ids for g in orders_repo.groups_for_page(db, p)
                    if all(s.status in FINISHED for s in g.sections) and not _held(g, hold_since)}
    customers = save_customers(db, now, only_ids)
    customers_blocked = customers["connected"] and customers["error"] is not None
    summary = {"customers_saved": customers["saved"], "customers_error": customers["error"],
               "pages": 0, "orders_saved": 0, "rows_written": 0, "orders_deleted_unsaved": 0,
               "orders_kept": 0, "failed_pages": []}

    links = connect.links_for_pages(db, page_ids)
    for page_id in page_ids:
        groups = orders_repo.groups_for_page(db, page_id)
        due = [g for g in groups if not _held(g, hold_since)]
        if customers_blocked:
            due = [g for g in due if g.customer_saved_at is not None]     # their customer must reach the sheet first
        if only_finished:
            due = [g for g in due if all(s.status in FINISHED for s in g.sections)]
        summary["orders_kept"] += len(groups) - len(due)
        if not due:
            continue
        summary["pages"] += 1
        link = links.get(page_id)
        if link is not None and link.spreadsheet_id:
            try:
                summary["rows_written"] += write_page(db, link, due, now)
                link.last_export_at, link.last_error = now, None
                db.commit()
                summary["orders_saved"] += order_cleanup.delete_groups(db, due)["deleted"]
                _resolve_failure(db, page_id)
                continue
            except gs.GoogleError as exc:
                db.rollback()
                connect.record_error(db, link, str(exc))
                summary["failed_pages"].append(str(page_id))
                _notify_failure(db, page_id, str(exc))
                logger.warning("[ORDER EXPORT] page %s failed: %s", page_id, exc)
        if only_finished:
            continue
        stale = [g for g in due if g.created_at and g.created_at < stale_before]
        summary["orders_deleted_unsaved"] += order_cleanup.delete_groups(db, stale)["deleted"]
        summary["orders_kept"] += len(due) - len(stale)
    return summary
