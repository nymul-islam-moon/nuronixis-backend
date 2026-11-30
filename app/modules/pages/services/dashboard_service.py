"""The shop's home screen: one short summary of every panel (Products, Orders, Messages, account).

Products are counted as products, not option rows (a product with three options counts once). Messages exist
only for 24 hours after the customer's last message, so only what is open now is counted.
"""
from __future__ import annotations

from collections import Counter

from sqlalchemy.orm import Session

from app import models
from app.constants import OrderStatus, ReviewStatus
from app.integrations import live_inbox, redis_timers
from app.modules.catalog.services import product_service
from app.modules.customers.services import order_stats, waiting_service
from app.modules.sheets.services import google_connect_service

IN_REVIEW = {ReviewStatus.PENDING.value, ReviewStatus.SUBMITTED.value, ReviewStatus.PROCESSING.value}


def _status(row) -> str:
    return str(getattr(row.review_status, "value", row.review_status))


def _products(db: Session, page_id) -> dict:
    groups: dict[str, list] = {}
    for r in product_service.dashboard_rows(db, page_id):
        groups.setdefault(r.group_key or str(r.id), []).append(r)
    live = held = out = review = rejected = failed = 0
    reasons: Counter = Counter()
    for rows in groups.values():
        status = {_status(r) for r in rows}
        live_rows = [r for r in rows if _status(r) == ReviewStatus.LIVE.value]
        selling = [r for r in live_rows if (r.sale_status or "continue") != "hold"]
        if selling:
            live += 1
        if any(r.stock == 0 for r in rows):       # stock out: any option at exactly 0 (same as the Products filter)
            out += 1
        if any((r.sale_status or "continue") == "hold" for r in live_rows):
            held += 1
        if status & IN_REVIEW:
            review += 1
        if ReviewStatus.REJECTED.value in status:
            rejected += 1
            reasons.update({(r.rejection_reason or "No reason given").strip()[:80]
                            for r in rows if _status(r) == ReviewStatus.REJECTED.value})
        if ReviewStatus.FAILED.value in status:
            failed += 1
    return {"total": len(groups), "live": live, "on_hold": held, "out_of_stock": out, "in_review": review,
            "rejected": rejected, "failed": failed,
            "rejected_reasons": [{"reason": k, "count": v} for k, v in reasons.most_common(3)]}


def _orders(db: Session, page: models.Page) -> dict:
    page_id = page.id
    counts = {str(getattr(k, "value", k)): v for k, v in order_stats.status_counts(db, page_id).items()}
    sheet = google_connect_service.describe(google_connect_service.link_for_page(db, page_id))
    return {"to_review": counts.get(OrderStatus.AWAITING_ADMIN_REVIEW.value, 0),
            "payment_to_fix": counts.get(OrderStatus.AWAITING_PAYMENT_CORRECTION.value, 0),
            "preorder": counts.get(OrderStatus.PREORDER.value, 0),
            "approved": counts.get(OrderStatus.CONFIRMED.value, 0),
            "cancelled": counts.get(OrderStatus.CANCELLED.value, 0),
            "total": sum(counts.values()),
            "completed_total": page.orders_completed or 0,          # confirmed over the Page's whole life
            "sales_total": float(page.sales_completed or 0),
            "customers_total": page.customers_completed or 0,       # different customers served, all time
            "sheet_connected": bool(sheet.get("connected")), "last_export_at": sheet.get("last_export_at")}


def _messages(db: Session, page: models.Page) -> dict:
    waiting = len(waiting_service.list_waiting(db, page.id))
    meta_id = page.meta_page_id
    if not meta_id:
        return {"connected": False, "conversations": 0, "need_reply": 0, "in_queue": 0,
                "slow": 0, "stop": 0, "waiting": waiting}
    from app.modules.pages.services import inbox_service       # noqa: PLC0415 — inbox_service is heavier to import
    customers = live_inbox.list_customers(meta_id)
    inbox_service.active_rules(db, page, customers)
    rules = Counter(k for c in customers for k in c.get("rules_on", []))
    queued = redis_timers.count_keys(f"nuronixis:combine:pending:{meta_id}:*") or 0
    return {"connected": True, "conversations": len(customers),
            "need_reply": sum(1 for c in customers if c.get("last_writer") == "customer"),
            "in_queue": queued + redis_timers.get_int(f"nuronixis:page-busy:{meta_id}"),
            "slow": rules["slow"], "stop": rules["stop"], "waiting": waiting}


def summary(db: Session, page: models.Page) -> dict:
    # Notifications are not here: the strip at the top of every panel and the sidebar count show them.
    return {"products": _products(db, page.id), "orders": _orders(db, page), "messages": _messages(db, page)}
