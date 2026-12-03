"""Repository for the Product model.

Products belong to a single Page. Add page-scoped query methods here and
migrate call sites over from ad-hoc db.query() as each site is touched.
"""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models
from app.constants import ReviewStatus, SaleStatus


def sellable_filter():
    """Filter for products the bot may offer: live AND not on hold.
    A held product keeps its slot and enrichment but is invisible to
    customers (search, name / post-link lookup, catalog, cart)."""
    return (
        models.Product.review_status == ReviewStatus.LIVE,
        models.Product.sale_status == SaleStatus.CONTINUE,
    )


def count_for_page(db: Session, page_id: uuid.UUID) -> int:
    return (
        db.query(models.Product)
        .filter(models.Product.page_id == page_id)
        .count()
    )


# Review states that hold a plan slot: a product holds one once it is sent for review. Pending products
# (not sent yet) and rejected ones (the owner must fix and resend them) hold none.
SLOT_OCCUPYING_STATUSES = (
    ReviewStatus.SUBMITTED, ReviewStatus.PROCESSING, ReviewStatus.LIVE, ReviewStatus.FAILED,
)
# Products on the Page's list that are not rejected: these are the product groups a new row can join.
LISTED_STATUSES = (ReviewStatus.PENDING,) + SLOT_OCCUPYING_STATUSES


def _slot_key():
    """A slot is a product group, not each variant: rows without a group count on their own."""
    from sqlalchemy import Text, cast, func
    return func.coalesce(models.Product.group_key, cast(models.Product.id, Text))


def _count_groups(db: Session, page_id: uuid.UUID, statuses: tuple) -> int:
    from sqlalchemy import func
    return (
        db.query(func.count(func.distinct(_slot_key())))
        .filter(models.Product.page_id == page_id, models.Product.review_status.in_(statuses))
        .scalar()
        or 0
    )


def count_products_grouped(db: Session, page_id: uuid.UUID, live_only: bool = False) -> int:
    """Products of a Page in any state (or only live ones), each product with its variants counted once."""
    from sqlalchemy import func
    q = db.query(func.count(func.distinct(_slot_key()))).filter(models.Product.page_id == page_id)
    if live_only:
        q = q.filter(models.Product.review_status == ReviewStatus.LIVE)
    return q.scalar() or 0


def count_slot_occupying_for_page(db: Session, page_id: uuid.UUID) -> int:
    """Products that hold a plan slot — the single source for both the
    review cap and the "slots used" shown on the subscription page."""
    return _count_groups(db, page_id, SLOT_OCCUPYING_STATUSES)


def count_slot_occupying_by_page(db: Session, page_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """count_slot_occupying_for_page for many Pages in one query (Pages with none are left out)."""
    from sqlalchemy import func
    if not page_ids:
        return {}
    rows = (
        db.query(models.Product.page_id, func.count(func.distinct(_slot_key())))
        .filter(models.Product.page_id.in_(page_ids), models.Product.review_status.in_(SLOT_OCCUPYING_STATUSES))
        .group_by(models.Product.page_id)
        .all()
    )
    return {page_id: count for page_id, count in rows}


def count_listed_for_page(db: Session, page_id: uuid.UUID) -> int:
    """Products on the Page's list (pending or holding a slot), each product group counted once."""
    return _count_groups(db, page_id, LISTED_STATUSES)


def slot_holding_keys(db: Session, page_id: uuid.UUID, keys: set[str]) -> set[str]:
    """Which of these product groups (group_key, or the id of a product without one) already hold a slot."""
    if not keys:
        return set()
    key = _slot_key()
    rows = (
        db.query(key)
        .filter(models.Product.page_id == page_id,
                models.Product.review_status.in_(SLOT_OCCUPYING_STATUSES),
                key.in_(list(keys)))
        .distinct()
        .all()
    )
    return {r[0] for r in rows}


def group_exists(db: Session, page_id: uuid.UUID, group_key: str) -> bool:
    """Is there already a product group with this key on the Page (pending or holding a slot)?"""
    return (
        db.query(models.Product.id)
        .filter(
            models.Product.page_id == page_id,
            models.Product.group_key == group_key,
            models.Product.review_status.in_(LISTED_STATUSES),
        )
        .first()
        is not None
    )


def group_rows(db: Session, page_id: uuid.UUID, group_key: str, statuses: tuple) -> list[models.Product]:
    """The variant rows of one product group in the given review states, in creation order."""
    return (db.query(models.Product)
            .filter(models.Product.page_id == page_id, models.Product.group_key == group_key,
                    models.Product.review_status.in_(statuses))
            .order_by(models.Product.created_at, models.Product.product_name)
            .all())


def group_keys_for_ids(db: Session, page_id: uuid.UUID, ids: list[str]) -> dict[str, str]:
    """{product id: its product key} — the group_key, or the id itself for a product without variants."""
    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return {}
    rows = (db.query(models.Product.id, models.Product.group_key)
            .filter(models.Product.page_id == page_id, models.Product.id.in_(wanted)).all())
    return {str(r.id): r.group_key or str(r.id) for r in rows}


def dashboard_rows(db: Session, page_id: uuid.UUID) -> list:
    """Every product row of a Page with what the dashboard counts (light columns only)."""
    return (db.query(models.Product.id, models.Product.group_key, models.Product.review_status,
                     models.Product.sale_status, models.Product.stock, models.Product.rejection_reason)
            .filter(models.Product.page_id == page_id).all())


def option_info_for_ids(db: Session, page_id: uuid.UUID, ids: list[str]) -> dict[str, tuple[str | None, int | None]]:
    """{product id: (group_key, option_no)}."""
    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return {}
    rows = (db.query(models.Product.id, models.Product.group_key, models.Product.option_no)
            .filter(models.Product.page_id == page_id, models.Product.id.in_(wanted)).all())
    return {str(r.id): (r.group_key, r.option_no) for r in rows}


def unnumbered_options(db: Session, page_id: uuid.UUID, group_key: str) -> list[models.Product]:
    """Variants of a product group without an option number yet, oldest first."""
    return (db.query(models.Product)
            .filter(models.Product.page_id == page_id, models.Product.group_key == group_key,
                    models.Product.option_no.is_(None), models.Product.variant_attrs != {})
            .order_by(models.Product.created_at, models.Product.id).all())


def get_by_option(db: Session, page_id: uuid.UUID, group_key: str, option_no: int) -> models.Product | None:
    return (db.query(models.Product)
            .filter(models.Product.page_id == page_id, models.Product.group_key == group_key,
                    models.Product.option_no == option_no).first())


def variant_count(db: Session, page_id: uuid.UUID, group_key: str) -> int:
    return db.query(models.Product).filter(
        models.Product.page_id == page_id, models.Product.group_key == group_key).count()


def list_submitted(db: Session) -> list[models.Product]:
    """Every product awaiting admin review, newest first."""
    return (db.query(models.Product)
            .filter(models.Product.review_status == ReviewStatus.SUBMITTED)
            .order_by(models.Product.updated_at.desc())
            .all())


def submitted_in_group(db: Session, page_id: uuid.UUID, group_key: str) -> list[models.Product]:
    """The variants of one product group that are awaiting review."""
    return (db.query(models.Product)
            .filter(models.Product.page_id == page_id,
                    models.Product.group_key == group_key,
                    models.Product.review_status == ReviewStatus.SUBMITTED)
            .order_by(models.Product.created_at)
            .all())


def count_submitted_for_page(db: Session, page_id: uuid.UUID) -> int:
    """Products of this Page waiting for the super admin's review, each product with its variants counted once."""
    return _count_groups(db, page_id, (ReviewStatus.SUBMITTED,))


def cost_totals_for_page(db: Session, page_id: uuid.UUID) -> tuple[float, float]:
    """Sum of enrichment cost across every product on this page.
    Returns (usd, bdt) as plain floats — DB stores Decimal but we serialise
    to JSON for the admin UI, and admin UI doesn't care about sub-cent precision."""
    from sqlalchemy import func
    row = (
        db.query(
            func.coalesce(func.sum(models.Product.cost_usd), 0),
            func.coalesce(func.sum(models.Product.cost_bdt), 0),
        )
        .filter(models.Product.page_id == page_id)
        .one()
    )
    return float(row[0] or 0), float(row[1] or 0)


def get_by_id_for_page(db: Session, product_id: uuid.UUID, page_id: uuid.UUID) -> models.Product | None:
    return (
        db.query(models.Product)
        .filter(models.Product.id == product_id, models.Product.page_id == page_id)
        .first()
    )


def discount_summary(db: Session, page_id: uuid.UUID) -> tuple[int, int]:
    """(sellable products, of which with a discount price lower than the price)."""
    rows = db.query(models.Product.price, models.Product.discount_price).filter(
        models.Product.page_id == page_id, *sellable_filter()).all()
    discounted = sum(1 for pr, dp in rows if dp is not None and pr is not None and float(dp) < float(pr))
    return len(rows), discounted




def product_status_breakdown(db: Session, page_id: uuid.UUID) -> dict:
    """Real count of this page's products by review_status, straight from
    the products table — not the entitlement ledger's slot-consumption
    arithmetic. The two numbers CAN differ (e.g. a product stuck in
    'processing', or one that failed enrichment and never went live), and
    that gap is exactly the signal an admin needs to see.
    A product with all its variants counts once (per status, and once in the total even when its variants are in
    different states)."""
    from sqlalchemy import func
    rows = (
        db.query(models.Product.review_status, func.count(func.distinct(_slot_key())))
        .filter(models.Product.page_id == page_id)
        .group_by(models.Product.review_status)
        .all()
    )
    counts = {status.value: 0 for status in ReviewStatus}
    for status, n in rows:
        counts[status] = n
    counts["total"] = count_products_grouped(db, page_id)
    return counts


def list_for_page(
    db: Session,
    page_id: uuid.UUID,
    offset: int = 0,
    limit: int = 20,
    only_ok: bool = False,
) -> list[models.Product]:
    """List products for a page, newest first. If only_ok, filter to review_status='live'."""
    q = db.query(models.Product).filter(models.Product.page_id == page_id)
    if only_ok:
        q = q.filter(models.Product.review_status == ReviewStatus.LIVE)
    return q.order_by(models.Product.created_at.desc()).offset(offset).limit(limit).all()


PAGE_SORTS = {
    "created_at": models.Product.created_at,
    "product_name": models.Product.product_name,
    "price": models.Product.price,
    "stock": models.Product.stock,
    "cost_usd": models.Product.cost_usd,
}


def list_page_rows(db: Session, page_id: uuid.UUID, params) -> tuple[list[models.Product], int]:
    """One page of a Page's option rows for the admin and manager panels: ?q (name, category) &sort &order."""
    from app.core.list_query import paginate, search, sorted_by  # noqa: PLC0415
    q = db.query(models.Product).filter(models.Product.page_id == page_id)
    q = search(q, params.q, models.Product.product_name, models.Product.category)
    q = sorted_by(q, params, PAGE_SORTS, default="created_at", tiebreak=models.Product.id)
    return paginate(q, params)


def list_all_for_page(db: Session, page_id: uuid.UUID) -> list[models.Product]:
    """Return every product for a page (used by admin cost summary)."""
    return (
        db.query(models.Product)
        .filter(models.Product.page_id == page_id)
        .all()
    )


def top_selling_for_page(
    db: Session,
    page_id: uuid.UUID,
    limit: int = 100,
    category: str | None = None,
) -> list[models.Product]:
    """C3 — live products ordered by sold_count DESC, price ASC as tiebreak.
    A brand-new page (all sold_count=0) naturally falls to price-asc order.
    Optional category filter for per-category "top 5 selling" replies."""
    from sqlalchemy import case  # noqa: PLC0415
    effective_price = case(
        (models.Product.discount_price.isnot(None), models.Product.discount_price),
        else_=models.Product.price,
    )
    q = (
        db.query(models.Product)
        .filter(
            models.Product.page_id == page_id,
            *sellable_filter(),
        )
    )
    if category:
        q = q.filter(models.Product.category == category)
    return q.order_by(models.Product.sold_count.desc(), effective_price.asc()).limit(limit).all()


def pending_quantity_map(db: Session, page_id: uuid.UUID) -> dict[uuid.UUID, int]:
    """Sum OrderItem.quantity per product_id across every Order in status
    'preorder' on this page. Returns {product_id: total_preorder_qty}.
    Products with no preorder demand are absent from the map."""
    from sqlalchemy import func  # noqa: PLC0415
    rows = (
        db.query(models.OrderItem.product_id, func.sum(models.OrderItem.quantity))
        .join(models.Order, models.Order.id == models.OrderItem.order_id)
        .filter(
            models.Order.page_id == page_id,
            models.Order.status == "preorder",
            models.OrderItem.product_id.isnot(None),
        )
        .group_by(models.OrderItem.product_id)
        .all()
    )
    return {pid: int(total or 0) for pid, total in rows if pid is not None}


def next_preorder_line(db: Session, product_id: uuid.UUID) -> Optional[models.OrderItem]:
    """FIFO — the oldest OrderItem belonging to a preorder Order for this
    product, or None. Used by the product edit modal to hint the refill qty."""
    return (
        db.query(models.OrderItem)
        .join(models.Order, models.Order.id == models.OrderItem.order_id)
        .filter(
            models.OrderItem.product_id == product_id,
            models.Order.status == "preorder",
        )
        .order_by(models.Order.created_at.asc(), models.OrderItem.id.asc())
        .first()
    )


def increment_sold_count(
    db: Session, product_id: uuid.UUID, delta: int
) -> None:
    """Bump sold_count by `delta` (usually the OrderItem.quantity). Atomic
    UPDATE so concurrent approves on different orders can't lose a count."""
    if delta <= 0:
        return
    db.query(models.Product).filter(models.Product.id == product_id).update(
        {models.Product.sold_count: models.Product.sold_count + delta},
        synchronize_session=False,
    )


def list_distinct_categories_for_page(
    db: Session, page_id: uuid.UUID
) -> list[str | None]:
    """Return each distinct category value present on a page's live products."""
    rows = (
        db.query(models.Product.category)
        .filter(
            models.Product.page_id == page_id,
            *sellable_filter(),
        )
        .distinct()
        .all()
    )
    return [cat for (cat,) in rows]


def get_by_id(db: Session, product_id: uuid.UUID) -> models.Product | None:
    return db.query(models.Product).filter(models.Product.id == product_id).first()


def list_submitted_page(db: Session, params) -> tuple[list[models.Product], int]:
    """One page of products awaiting admin review, newest activity first, with the total."""
    from app.core.list_query import paginate, search  # noqa: PLC0415
    q = db.query(models.Product).filter(models.Product.review_status == ReviewStatus.SUBMITTED)
    q = search(q, params.q, models.Product.product_name, models.Product.category)
    q = q.order_by(models.Product.updated_at.desc(), models.Product.id)
    return paginate(q, params)


def get_name(db: Session, product_id: uuid.UUID) -> str | None:
    row = db.query(models.Product.product_name).filter(models.Product.id == product_id).first()
    return row[0] if row else None


def stock_by_ids(db: Session, product_ids) -> dict:
    """{product id: stock (0 when unset)} for the given ids."""
    ids = list(product_ids)
    if not ids:
        return {}
    rows = db.query(models.Product.id, models.Product.stock).filter(models.Product.id.in_(ids)).all()
    return {pid: int(stock or 0) for pid, stock in rows}


def first_created_at_by_page(db: Session, page_ids: list[uuid.UUID]) -> dict:
    """S3.M6 — returns {page_id: earliest_product_created_at} for the given
    pages. Pages with no products are omitted. One aggregation query."""
    from sqlalchemy import func
    if not page_ids:
        return {}
    rows = (
        db.query(
            models.Product.page_id,
            func.min(models.Product.created_at).label("first_at"),
        )
        .filter(models.Product.page_id.in_(page_ids))
        .group_by(models.Product.page_id)
        .all()
    )
    return {r.page_id: r.first_at for r in rows}


def set_stock(db: Session, product: models.Product, new_stock: int) -> models.Product:
    product.stock = new_stock
    db.commit()
    db.refresh(product)
    return product


def delete_by_id(db: Session, product_id: uuid.UUID) -> str | None:
    """Admin-side bulk-delete: no page-scope required. Returns product_name."""
    product = db.query(models.Product).filter(models.Product.id == product_id).first()
    if not product:
        return None
    name = product.product_name
    db.delete(product)
    db.commit()
    return name


def list_stale_processing(db: Session, older_than) -> list[models.Product]:
    """Products still in `processing` whose row hasn't changed since
    `older_than` — their enrichment job never ran or died."""
    return (
        db.query(models.Product)
        .filter(
            models.Product.review_status == ReviewStatus.PROCESSING,
            models.Product.updated_at < older_than,
        )
        .all()
    )


def oldest_processing_updated_at(db: Session):
    """The oldest change time of a product still in `processing` (None when there is none)."""
    P = models.Product
    return db.query(func.min(P.updated_at)).filter(P.review_status == ReviewStatus.PROCESSING).scalar()
