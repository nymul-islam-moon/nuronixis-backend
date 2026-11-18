"""What the spreadsheets look like.

A shop owner's "<Page name>_order_records" has one tab per kind of order, so anyone can tell them apart:
Confirmed, Unconfirmed (waiting for approval or a payment fix), Preorders and Cancelled. One row per
order part (ready-to-ship or pre-order). The last column (hidden) holds the order's data so an
unconfirmed order or preorder can be fetched back into the system exactly.

The super admin's "Nuronixis_customer_records" has one Customers tab: one row per order's customer."""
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
ADMIN_HEADER = ["Date", "Page", "Customer", "Phone", "Address", "Order code", "Customer ID"]
ADMIN_PSID_COL = len(ADMIN_HEADER) - 1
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
