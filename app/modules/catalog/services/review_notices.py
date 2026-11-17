"""The super admin's notice "N products waiting for review", one line per Page.

`refresh` is called when a Page owner submits products (a new occurrence) and after the super admin approves or
rejects (quietly: the count goes down, and the line is resolved when nothing of that Page waits any more)."""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app.modules.admin.services import notification_service
from app.modules.catalog.repositories import product_repo

REVIEW_LINK = "/console/reviews"


def refresh(db: Session, page_id: uuid.UUID, *, submitted_now: bool = False) -> None:
    from app.modules.pages.services import page_service   # noqa: PLC0415 — pages imports catalog at load time
    key = f"review:{page_id}"
    try:
        waiting = product_repo.count_submitted_for_page(db, page_id)
    except Exception:  # noqa: BLE001 — a notice never breaks the submit / review itself
        return
    if waiting == 0:
        notification_service.resolve(db, notification_service.ADMIN, key, "Reviewed")
        return
    page = page_service.get_page(db, page_id)
    if page is None:
        return
    name = page.page_name or page.page_username
    notification_service.raise_notice(
        db, notification_service.ADMIN, kind="products_waiting", category="products", severity="info", label="Products to review",
        title=f"{name} · {waiting} product{'s' if waiting != 1 else ''} waiting for review",
        body="Approve or reject them in Product Review.", link=REVIEW_LINK, page=page,
        dedupe_key=key, details={"Waiting": waiting}, quiet=not submitted_now)


def product_names(rows) -> list[str]:
    """One name per product (its base name), in order: the variants of a product count once."""
    return list(dict.fromkeys((r.base_name or r.product_name) for r in rows if (r.base_name or r.product_name)))


def tell_owner(db: Session, page_id: uuid.UUID, *, approved: bool, names: list[str], reason: str | None = None,
               variants: int | None = None) -> None:
    """The super admin decided on some of this Page's products: tell the Page owner.
    names: one per product (see product_names); variants: how many variant rows that covers, when more."""
    names = list(dict.fromkeys(n for n in names if n))
    if not names:
        return
    n = len(names)
    shown = ", ".join(names[:5]) + (f" and {n - 5} more" if n > 5 else "")
    extra = {"Variants": variants} if variants and variants > n else {}
    owner = notification_service.page_owner(page_id)
    if approved:
        notification_service.raise_notice(
            db, owner, kind="products_approved", category="products", severity="info", label="Products approved",
            title=f"{n} product{'s' if n != 1 else ''} approved",
            body="They are being prepared and go live for your customers in a few minutes.",
            link="/shop/products", page_id=page_id, details={"Products": shown, **extra})
    else:
        notification_service.raise_notice(
            db, owner, kind="products_rejected", category="products", severity="warning", label="Products rejected",
            title=f"{n} product{'s' if n != 1 else ''} rejected",
            body=f"Reason: {reason}" if reason else "Fix them and send them for review again.",
            link="/shop/products/upload", page_id=page_id, details={"Products": shown, **extra, "Reason": reason})
