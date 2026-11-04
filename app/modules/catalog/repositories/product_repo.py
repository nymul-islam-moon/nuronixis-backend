"""Repository for the Product model.

Products belong to a single Page. Add page-scoped query methods here and
migrate call sites over from ad-hoc db.query() as each site is touched.
"""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy.orm import Session

from app import models
from app.constants import ReviewStatus, SaleStatus


def _sellable():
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


# Review states that hold a plan slot. Rejected products don't (the owner must
# fix and resubmit them, and the upload cap ignores them).
SLOT_OCCUPYING_STATUSES = (
    ReviewStatus.PENDING, ReviewStatus.SUBMITTED, ReviewStatus.PROCESSING,
    ReviewStatus.LIVE, ReviewStatus.FAILED,
)


def count_slot_occupying_for_page(db: Session, page_id: uuid.UUID) -> int:
    """Products that occupy a plan slot — the single source for both the
    upload cap and the "slots used" shown on the subscription page."""
    from sqlalchemy import Text, cast, func
    # A slot is a product group, not each variant: rows without a group count on their own.
    return (
        db.query(func.count(func.distinct(func.coalesce(models.Product.group_key, cast(models.Product.id, Text)))))
        .filter(
            models.Product.page_id == page_id,
            models.Product.review_status.in_(SLOT_OCCUPYING_STATUSES),
        )
        .scalar()
        or 0
    )


def group_exists(db: Session, page_id: uuid.UUID, group_key: str) -> bool:
    """Is there already a product group with this key on the Page (any status that holds a slot)?"""
    return (
        db.query(models.Product.id)
        .filter(
            models.Product.page_id == page_id,
            models.Product.group_key == group_key,
            models.Product.review_status.in_(SLOT_OCCUPYING_STATUSES),
        )
        .first()
        is not None
    )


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


def count_live_for_page(db: Session, page_id: uuid.UUID) -> int:
    """Products the bot will actually serve — review_status = 'live'."""
    return (
        db.query(models.Product)
        .filter(
            models.Product.page_id == page_id,
            models.Product.review_status == ReviewStatus.LIVE,
        )
        .count()
    )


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


def name_key(name: str) -> str:
    """How product names are compared for uniqueness: ignoring case and
    surrounding spaces (the bot's name lookup does the same)."""
    return (name or "").strip().lower()


def existing_names_for_page(db: Session, page_id: uuid.UUID, names: list[str]) -> set[str]:
    """Which of `names` are already taken on this page, as `name_key`s."""
    from sqlalchemy import func
    keys = sorted({name_key(n) for n in names if name_key(n)})
    if not keys:
        return set()
    rows = (
        db.query(func.lower(func.trim(models.Product.product_name)))
        .filter(models.Product.page_id == page_id,
                func.lower(func.trim(models.Product.product_name)).in_(keys))
        .all()
    )
    return {r[0] for r in rows}


def get_any_by_name_for_page(db: Session, page_id: uuid.UUID, name: str,
                             exclude_id: uuid.UUID | None = None) -> models.Product | None:
    """Another product of this page with the same name (any status, on Hold
    or not), compared with `name_key`. `exclude_id` skips the product being edited."""
    from sqlalchemy import func
    key = name_key(name)
    if not key:
        return None
    q = db.query(models.Product).filter(
        models.Product.page_id == page_id,
        func.lower(func.trim(models.Product.product_name)) == key,
    )
    if exclude_id is not None:
        q = q.filter(models.Product.id != exclude_id)
    return q.first()


def sellable_starting_with(db: Session, page_id: uuid.UUID, word: str, limit: int = 8) -> list[models.Product]:
    """Sellable products whose name starts with `word` (a brand such as "ACI"), cheapest first."""
    clean = (word or "").replace("%", "").replace("_", "").strip()
    if len(clean) < 2:
        return []
    return (
        db.query(models.Product)
        .filter(models.Product.page_id == page_id, models.Product.product_name.ilike(f"{clean}%"), *_sellable())
        .order_by(models.Product.product_name.asc())
        .limit(limit)
        .all()
    )


def names_containing_any(db: Session, page_id: uuid.UUID, words: list[str], limit: int = 50) -> list[str]:
    """Names of this page's live products (on Hold or not) that contain any of
    `words`. Used only as a vocabulary of product-name words, never shown."""
    from sqlalchemy import or_
    clean = [w.replace("%", "").replace("_", "") for w in words[:8] if len(w) >= 2]
    if not clean:
        return []
    rows = (
        db.query(models.Product.product_name)
        .filter(
            models.Product.page_id == page_id,
            models.Product.review_status == ReviewStatus.LIVE,
            or_(*[models.Product.product_name.ilike(f"%{w}%") for w in clean]),
        )
        .limit(limit)
        .all()
    )
    return [r[0] for r in rows]


def get_by_name_for_page(
    db: Session, page_id: uuid.UUID, product_name: str, *, live_only: bool = True
) -> models.Product | None:
    """S7.M2 — case-insensitive lookup of a product by name on a page.
    Sellable products only by default (live, not on hold) — this feeds the
    customer-facing cart and direct-name replies."""
    from sqlalchemy import func
    needle = (product_name or "").strip()
    if not needle:
        return None
    q = db.query(models.Product).filter(
        models.Product.page_id == page_id,
        func.lower(models.Product.product_name) == needle.lower(),
    )
    if live_only:
        q = q.filter(*_sellable())
    return q.first()


def discount_summary(db: Session, page_id: uuid.UUID) -> tuple[int, int]:
    """(sellable products, of which with a discount price lower than the price)."""
    rows = db.query(models.Product.price, models.Product.discount_price).filter(
        models.Product.page_id == page_id, *_sellable()).all()
    discounted = sum(1 for pr, dp in rows if dp is not None and pr is not None and float(dp) < float(pr))
    return len(rows), discounted


def sellable_in_groups(db: Session, page_id: uuid.UUID, group_keys: list[str]) -> list[models.Product]:
    """Sellable variants (live, not on hold) of the given product groups, in creation order."""
    if not group_keys:
        return []
    return (db.query(models.Product)
            .filter(models.Product.page_id == page_id, models.Product.group_key.in_(group_keys), *_sellable())
            .order_by(models.Product.created_at, models.Product.product_name)
            .all())


def get_sellable_by_ids(db: Session, page_id: uuid.UUID, ids: list[str]) -> list[models.Product]:
    """Sellable products (live, not on hold) of a page by id, in the order given.
    Unknown, other-page or unsellable ids are simply absent from the result."""
    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return []
    rows = (
        db.query(models.Product)
        .filter(models.Product.page_id == page_id, models.Product.id.in_(wanted), *_sellable())
        .all()
    )
    by_id = {str(r.id): r for r in rows}
    return [by_id[i] for i in wanted if i in by_id]


# Query parameters that identify the post itself (permalink.php,
# photo.php, watch). Everything else (mibextid, rdid, __cft__, ...) is
# tracking noise added by the share sheet and must not affect matching.
_POST_ID_PARAMS = ("story_fbid", "fbid", "id", "v", "set")


def normalize_post_url(url: str) -> str:
    """Canonical form of a Facebook post URL for equality matching:
    lowercase, no scheme, no www./m./web./mbasic. prefix, no fragment, only
    post-identifying query params (sorted), no trailing slash."""
    from urllib.parse import parse_qsl, urlsplit
    raw = (url or "").strip().lower()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    host = parts.netloc
    for prefix in ("www.", "m.", "web.", "mbasic."):
        if host.startswith(prefix):
            host = host[len(prefix):]
            break
    path = parts.path.rstrip("/")
    keep = sorted((k, v) for k, v in parse_qsl(parts.query) if k in _POST_ID_PARAMS)
    query = "&".join(f"{k}={v}" for k, v in keep)
    return f"{host}{path}" + (f"?{query}" if query else "")


def find_by_post_link_for_page(
    db: Session, page_id: uuid.UUID, url: str
) -> models.Product | None:
    """Match a customer-supplied URL against stored product post_links on this
    page. Exact match first, then equality of the normalized forms (scheme,
    host prefix, tracking params and trailing slash ignored).

    Never a substring match: the page's own URL is contained in every post
    link, so substring matching returned an arbitrary product for it."""
    from sqlalchemy import func
    needle = (url or "").strip()
    if not needle:
        return None
    exact = (
        db.query(models.Product)
        .filter(
            models.Product.page_id == page_id,
            *_sellable(),
            models.Product.post_link.isnot(None),
            func.lower(models.Product.post_link) == needle.lower(),
        )
        .first()
    )
    if exact is not None:
        return exact
    wanted = normalize_post_url(needle)
    if not wanted:
        return None
    candidates = (
        db.query(models.Product.id, models.Product.post_link)
        .filter(
            models.Product.page_id == page_id,
            *_sellable(),
            models.Product.post_link.isnot(None),
        )
        .all()
    )
    for product_id, post_link in candidates:
        if normalize_post_url(post_link) == wanted:
            return db.query(models.Product).filter(models.Product.id == product_id).first()
    return None


def list_product_names_for_page(db: Session, page_id: uuid.UUID) -> list[str]:
    """Return every live product_name for a page (used for slot counting)."""
    return [
        pname for (pname,) in
        db.query(models.Product.product_name)
        .filter(
            models.Product.page_id == page_id,
            models.Product.review_status == ReviewStatus.LIVE,
        )
        .all()
    ]


def product_status_breakdown(db: Session, page_id: uuid.UUID) -> dict:
    """Real count of this page's products by review_status, straight from
    the products table — not the entitlement ledger's slot-consumption
    arithmetic. The two numbers CAN differ (e.g. a product stuck in
    'processing', or one that failed enrichment and never went live), and
    that gap is exactly the signal an admin needs to see."""
    from sqlalchemy import func
    rows = (
        db.query(models.Product.review_status, func.count(models.Product.id))
        .filter(models.Product.page_id == page_id)
        .group_by(models.Product.review_status)
        .all()
    )
    counts = {status.value: 0 for status in ReviewStatus}
    for status, n in rows:
        counts[status] = n
    counts["total"] = sum(counts.values())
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


def list_all_for_page(db: Session, page_id: uuid.UUID) -> list[models.Product]:
    """Return every product for a page (used by admin cost summary)."""
    return (
        db.query(models.Product)
        .filter(models.Product.page_id == page_id)
        .all()
    )


def find_cheapest_for_page(
    db: Session,
    page_id: uuid.UUID,
    max_price: float | None = None,
    limit: int = 5,
) -> list[models.Product]:
    """Return live products sorted by effective price ascending. Optionally capped at max_price."""
    from sqlalchemy import case
    effective_price = case(
        (models.Product.discount_price.isnot(None), models.Product.discount_price),
        else_=models.Product.price,
    )
    q = (
        db.query(models.Product)
        .filter(
            models.Product.page_id == page_id,
            *_sellable(),
        )
    )
    if max_price is not None:
        q = q.filter(effective_price <= max_price)
    return q.order_by(effective_price.asc()).limit(limit).all()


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
            *_sellable(),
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
            *_sellable(),
        )
        .distinct()
        .all()
    )
    return [cat for (cat,) in rows]


def list_by_category_for_page(
    db: Session,
    page_id: uuid.UUID,
    category: str,
    limit: int = 6,
) -> list[models.Product]:
    """Return up to `limit` live products in a specific category for a page,
    highest-stock first (ties broken by id). Used by the bot's category upsell."""
    return (
        db.query(models.Product)
        .filter(
            models.Product.page_id == page_id,
            models.Product.category == category,
            *_sellable(),
        )
        .order_by(models.Product.stock.desc(), models.Product.id)
        .limit(limit)
        .all()
    )


def get_by_id(db: Session, product_id: uuid.UUID) -> models.Product | None:
    return db.query(models.Product).filter(models.Product.id == product_id).first()


def list_submitted_page(db: Session, offset: int = 0, limit: int = 20) -> list[models.Product]:
    """Products awaiting admin review, newest activity first, one page of them."""
    return (db.query(models.Product)
            .filter(models.Product.review_status == ReviewStatus.SUBMITTED)
            .order_by(models.Product.updated_at.desc())
            .offset(offset).limit(limit).all())


def find_by_lower_name(db: Session, page_id: uuid.UUID, needle: str,
                       exclude_id: uuid.UUID | None = None) -> models.Product | None:
    """A product of this page whose name equals `needle` ignoring case (any status)."""
    from sqlalchemy import func
    q = db.query(models.Product).filter(models.Product.page_id == page_id,
                                        func.lower(models.Product.product_name) == needle.lower())
    if exclude_id:
        q = q.filter(models.Product.id != exclude_id)
    return q.first()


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


def delete_with_upload_cleanup(db: Session, product_id: uuid.UUID, page_id: uuid.UUID) -> str | None:
    """Delete a product by page-scoped id. Returns product_name or None if not found."""
    product = get_by_id_for_page(db, product_id, page_id)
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
