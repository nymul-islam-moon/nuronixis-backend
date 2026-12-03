"""What the bot tells the Page owner through their notifications: a new order. (A customer waiting for a human is
told by customers/waiting_service, where the wait starts and ends.)"""
from __future__ import annotations

from app import models
from app.modules.admin.services import notification_service


def new_order(db, page: models.Page, group: models.OrderGroup) -> None:
    """A customer placed an order through the bot. Never raises (raise_notice swallows its own errors)."""
    sections = list(getattr(group, "sections", []) or [])
    items = sum(len(s.items or []) for s in sections)
    preorder = any(s.section == "preorder" for s in sections)
    notification_service.raise_notice(
        db, notification_service.page_owner(page.id), kind="order_new", category="orders", severity="info",
        label="New order", title=f"New order {group.order_code}",
        body=f"{group.customer_name or 'A customer'} · ৳{group.total_price}" + (" · includes a pre-order" if preorder else ""),
        link="/shop/orders", page=page, ref_id=group.id,
        details={"Order": group.order_code, "Customer": group.customer_name, "Phone": group.customer_phone,
                 "Total": f"৳{group.total_price}", "Items": items, "Payment": group.payment_method,
                 "Pre-order": "yes" if preorder else None})
