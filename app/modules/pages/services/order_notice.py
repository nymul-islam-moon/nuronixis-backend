"""The messages a customer gets when the owner approves or cancels their order.

One place, used by the owner's real approval (pages router) and by the Bot Tester's
test approval, so the two can never differ."""
from __future__ import annotations

from sqlalchemy.orm import Session

from app import models
from app.modules.bot.messages import msg
from app.modules.customers.services import orders
from app.modules.pages.repositories import page_operator_repo


def _address(group: models.OrderGroup) -> str:
    return orders.compose_address({
        "district": group.district,
        "upazila": group.upazila,
        "union_area": group.union_area,
        "post_code": group.post_code,
        "street_address": group.street_address,
        "landmark": group.landmark,
    })


def approved_notice(db: Session, page: models.Page, group: models.OrderGroup) -> str:
    bp = page_operator_repo.get_business_profile(db, page.id)
    max_days = bp.max_delivery_days if bp else None
    contact_line = (
        msg.get("order.approved_contact_line", contact_phone=bp.contact_phone)
        if bp and bp.contact_phone else ""
    )
    return msg.get(
        "order.approved_confirmation",
        days=str(max_days) if max_days else "কয়েক",
        address=_address(group) or "—",
        contact_line=contact_line,
        page_name=page.page_name or "আমাদের পেজ",
    )


def cancelled_notice(db: Session, page: models.Page, group: models.OrderGroup) -> str:
    bp = page_operator_repo.get_business_profile(db, page.id)
    contact_line = (
        msg.get("order.approved_contact_line", contact_phone=bp.contact_phone)
        if bp and bp.contact_phone else ""
    )
    return msg.get(
        "order.cancelled_notice",
        order_code=group.order_code or "—",
        contact_line=contact_line,
        page_name=page.page_name or "আমাদের পেজ",
    )
