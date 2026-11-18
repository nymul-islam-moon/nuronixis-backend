"""Product lookups by name and post link, and the sellable-product searches the bot uses to
find what a customer is asking for. Counts, listings and writes stay in product_repo."""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app import models
from app.constants import ReviewStatus
from .product_repo import sellable_filter

# Query parameters that identify the post itself (permalink.php,
# photo.php, watch). Everything else (mibextid, rdid, __cft__, ...) is
# tracking noise added by the share sheet and must not affect matching.
_POST_ID_PARAMS = ("story_fbid", "fbid", "id", "v", "set")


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
        .filter(models.Product.page_id == page_id, models.Product.product_name.ilike(f"{clean}%"), *sellable_filter())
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
        q = q.filter(*sellable_filter())
    return q.first()


def sellable_in_groups(db: Session, page_id: uuid.UUID, group_keys: list[str]) -> list[models.Product]:
    """Sellable variants (live, not on hold) of the given product groups, in creation order."""
    if not group_keys:
        return []
    return (db.query(models.Product)
            .filter(models.Product.page_id == page_id, models.Product.group_key.in_(group_keys), *sellable_filter())
            .order_by(models.Product.created_at, models.Product.product_name)
            .all())


def sellable_group_names(db: Session, page_id: uuid.UUID) -> list[tuple[str, str]]:
    """(group_key, base name) of every product of the Page a customer can order (live, not on hold)."""
    from sqlalchemy import func
    rows = (db.query(models.Product.group_key, func.coalesce(models.Product.base_name, models.Product.product_name))
            .filter(models.Product.page_id == page_id, models.Product.group_key.isnot(None), *sellable_filter())
            .distinct().all())
    return [(k, n) for k, n in rows if k and n]


def sellable_names_by_category(db: Session, page_id: uuid.UUID) -> list[tuple[str, str]]:
    """(category, base name) of every product a customer can order, one row per product."""
    from sqlalchemy import func
    rows = (db.query(models.Product.category, func.coalesce(models.Product.base_name, models.Product.product_name))
            .filter(models.Product.page_id == page_id, *sellable_filter())
            .distinct().order_by(models.Product.category).all())
    return [(c or "", n) for c, n in rows if n]


def get_sellable_by_ids(db: Session, page_id: uuid.UUID, ids: list[str]) -> list[models.Product]:
    """Sellable products (live, not on hold) of a page by id, in the order given.
    Unknown, other-page or unsellable ids are simply absent from the result."""
    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return []
    rows = (
        db.query(models.Product)
        .filter(models.Product.page_id == page_id, models.Product.id.in_(wanted), *sellable_filter())
        .all()
    )
    by_id = {str(r.id): r for r in rows}
    return [by_id[i] for i in wanted if i in by_id]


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
            *sellable_filter(),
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
            *sellable_filter(),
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


def find_by_lower_name(db: Session, page_id: uuid.UUID, needle: str,
                       exclude_id: uuid.UUID | None = None) -> models.Product | None:
    """A product of this page whose name equals `needle` ignoring case (any status)."""
    from sqlalchemy import func
    q = db.query(models.Product).filter(models.Product.page_id == page_id,
                                        func.lower(models.Product.product_name) == needle.lower())
    if exclude_id:
        q = q.filter(models.Product.id != exclude_id)
    return q.first()
