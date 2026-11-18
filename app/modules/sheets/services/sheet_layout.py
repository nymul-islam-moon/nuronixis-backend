"""What the spreadsheets look like.

A shop owner's "<Page name>_order_records" has one tab per kind of order, so anyone can tell them apart:
Confirmed, Unconfirmed (waiting for approval or a payment fix), Preorders and Cancelled. One row per
order part (ready-to-ship or pre-order). The last column (hidden) holds the order's data so an
unconfirmed order or preorder can be fetched back into the system exactly.

The super admin's "Nuronixis_customer_records" has one Customers tab: one row per customer (phone number)."""
from __future__ import annotations

import re

CONFIRMED, UNCONFIRMED, PREORDERS, CANCELLED = "Confirmed", "Unconfirmed", "Preorders", "Cancelled"
PAGE_TABS = (CONFIRMED, UNCONFIRMED, PREORDERS, CANCELLED)
FETCH_TABS = (UNCONFIRMED, PREORDERS)
PAGE_HEADER = ["Order code", "Part", "Status", "Ordered at", "Customer", "Phone", "Address", "Products",
               "Items total", "Delivery charge", "Order total", "Payment method", "Payment phone",
               "Transaction ID", "Moved to sheet", "Data (do not edit)"]
DATA_COL = len(PAGE_HEADER) - 1                       # hidden column with the order's data
LAST_COL = "P"                                        # column letter of DATA_COL

CUSTOMERS = "Customers"
# One row per customer, by phone number: a repeat order updates the name, address, Page and date.
ADMIN_HEADER = ["Last order", "Page", "Customer", "Phone", "Address"]
ADMIN_PHONE_COL = 3
ADMIN_LAST_COL = "E"
ADMIN_TITLE = "Nuronixis_customer_records"


def page_title(page_name: str | None) -> str:
    name = re.sub(r"[^\w\- ]+", "", page_name or "Page", flags=re.UNICODE).strip() or "Page"
    return f"{name.replace(' ', '_')}_order_records"


def page_tabs() -> list[tuple[str, list[str]]]:
    return [(t, PAGE_HEADER) for t in PAGE_TABS]


def admin_tabs() -> list[tuple[str, list[str]]]:
    return [(CUSTOMERS, ADMIN_HEADER)]


def hide_data_column(tab_ids: dict) -> list[dict]:
    """batchUpdate requests that hide the data column on every order tab."""
    return [{"updateDimensionProperties": {
        "range": {"sheetId": sid, "dimension": "COLUMNS", "startIndex": DATA_COL, "endIndex": DATA_COL + 1},
        "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}}
        for title, sid in tab_ids.items() if title in PAGE_TABS]


# ── Colors and formatting ─────────────────────────────────────────────────────────────
# Each kind of order has its own color: the tab, its header row and its alternating row shade.

def _rgb(hex_color: str) -> dict:
    h = hex_color.lstrip("#")
    return {"red": int(h[0:2], 16) / 255, "green": int(h[2:4], 16) / 255, "blue": int(h[4:6], 16) / 255}


COLORS = {  # tab: (header and tab color, light row shade)
    CONFIRMED: ("#1E8E3E", "#E6F4EA"),
    UNCONFIRMED: ("#E37400", "#FEF3E0"),
    PREORDERS: ("#3F51B5", "#E8EAF6"),
    CANCELLED: ("#5F6368", "#F1F3F4"),
    CUSTOMERS: ("#1A73E8", "#E8F0FE"),
}
# Column widths in pixels, in header order.
PAGE_WIDTHS = [125, 110, 175, 165, 150, 120, 260, 320, 95, 110, 105, 125, 125, 140, 165, 100]
ADMIN_WIDTHS = [165, 170, 160, 125, 320]
_MONEY = {"type": "NUMBER", "pattern": '"৳"#,##0.##'}
_WRAP_PAGE = (6, 7)                     # Address, Products
_MONEY_PAGE = (8, 9, 10)                # Items total, Delivery charge, Order total


def style_requests(tab: str, sheet_id: int) -> list[dict]:
    """Make one tab look good: colored tab and bold white header, alternating row colors, column widths,
    wrapped long text, money format. Run once per tab (a tab with alternating colors counts as styled)."""
    main, light = COLORS.get(tab, ("#5F6368", "#F1F3F4"))
    is_admin = tab == CUSTOMERS
    widths = ADMIN_WIDTHS if is_admin else PAGE_WIDTHS
    ncols = len(widths)
    reqs = [
        {"updateSheetProperties": {"properties": {"sheetId": sheet_id, "tabColorStyle": {"rgbColor": _rgb(main)},
                                                  "gridProperties": {"frozenRowCount": 1}},
                                   "fields": "tabColorStyle,gridProperties.frozenRowCount"}},
        {"repeatCell": {"range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1},
                        "cell": {"userEnteredFormat": {
                            "backgroundColor": _rgb(main), "verticalAlignment": "MIDDLE",
                            "textFormat": {"bold": True, "foregroundColor": _rgb("#FFFFFF")}}},
                        "fields": "userEnteredFormat(backgroundColor,textFormat,verticalAlignment)"}},
        {"updateDimensionProperties": {"range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": 0,
                                                 "endIndex": 1}, "properties": {"pixelSize": 34}, "fields": "pixelSize"}},
        {"repeatCell": {"range": {"sheetId": sheet_id, "startRowIndex": 1},
                        "cell": {"userEnteredFormat": {"verticalAlignment": "TOP"}},
                        "fields": "userEnteredFormat.verticalAlignment"}},
        {"addBanding": {"bandedRange": {
            "range": {"sheetId": sheet_id, "startRowIndex": 0, "startColumnIndex": 0, "endColumnIndex": ncols},
            "rowProperties": {"headerColorStyle": {"rgbColor": _rgb(main)},
                              "firstBandColorStyle": {"rgbColor": _rgb("#FFFFFF")},
                              "secondBandColorStyle": {"rgbColor": _rgb(light)}}}}},
    ]
    for i, px in enumerate(widths):
        reqs.append({"updateDimensionProperties": {"range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                                                             "startIndex": i, "endIndex": i + 1},
                                                   "properties": {"pixelSize": px}, "fields": "pixelSize"}})
    wrap = (4,) if is_admin else _WRAP_PAGE
    for col in wrap:
        reqs.append({"repeatCell": {"range": {"sheetId": sheet_id, "startRowIndex": 1,
                                              "startColumnIndex": col, "endColumnIndex": col + 1},
                                    "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP"}},
                                    "fields": "userEnteredFormat.wrapStrategy"}})
    if not is_admin:
        for col in _MONEY_PAGE:
            reqs.append({"repeatCell": {"range": {"sheetId": sheet_id, "startRowIndex": 1,
                                                  "startColumnIndex": col, "endColumnIndex": col + 1},
                                        "cell": {"userEnteredFormat": {"numberFormat": _MONEY}},
                                        "fields": "userEnteredFormat.numberFormat"}})
        reqs += hide_data_column({tab: sheet_id})
    return reqs


def style_unstyled(info: dict, tabs: tuple) -> list[dict]:
    """Styling requests for the tabs in `tabs` that are not styled yet. info: gs.sheet_info result."""
    reqs = []
    for t in tabs:
        if t in info and not info[t]["styled"]:
            reqs += style_requests(t, info[t]["id"])
    return reqs
