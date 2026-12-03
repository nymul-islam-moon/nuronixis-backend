"""Page-owner product list, one PRODUCT per row: a product with its options (variants) is one group.

The group (not the option row) is what is paged, searched and sorted, so page 1 holds 20 products,
however many options each has. All filtering happens here, in SQL; nothing is sliced in Python.
"""
from __future__ import annotations

import re
import uuid
from typing import Optional

from sqlalchemy import Integer, Text, and_, cast, exists, func, or_, select
from sqlalchemy.orm import Session

from app import models
from app.core.list_query import ListParams, _contains_pattern, paginate
from fastapi import HTTPException

P = models.Product
PC = models.ProductCode
SELLING = ("all", "continue", "hold", "out")
GROUP_SORTS = ("created_at", "name", "price", "stock")


def group_key():
    """A product's identity: its group_key, or its own id for an older product without a group."""
    return func.coalesce(P.group_key, cast(P.id, Text))


def selling_clause(selling: str):
    """Row-level 'selling' filter: continue = not on hold, hold, out = stock exactly 0."""
    if selling == "hold":
        return P.sale_status == "hold"
    if selling == "continue":
        return P.sale_status != "hold"
    if selling == "out":
        return P.stock == 0
    return None


def search_words(term: str | None) -> list[str]:
    return [w for w in re.split(r"[\s()\[\],/]+", (term or "").lower()) if w]


def typed_code(term: str | None) -> Optional[str]:
    """`P101`, `p101`, `#101`, `[P101]`, `101` -> '101'; anything else -> None."""
    t = re.sub(r"[\[\]#\s-]", "", (term or "").strip().lower())
    t = re.sub(r"^p", "", t)
    return t if t.isdigit() else None


def _text_expr():
    return func.lower(
        func.coalesce(P.product_name, "") + " " + func.coalesce(P.base_name, "") + " "
        + func.coalesce(P.category, "") + " " + func.coalesce(cast(P.variant_attrs, Text), "")
    )


def search_clause(term: str | None):
    """Rows whose name, base name, category or option values contain every typed word, or whose product
    code (P101) or option code (P1012) is the typed number."""
    words = search_words(term)
    if not words:
        return None
    text = _text_expr()
    by_words = and_(*[text.like(_contains_pattern(w), escape="\\") for w in words])
    digits = typed_code(term)
    if digits is None:
        return by_words
    by_code = exists().where(and_(
        PC.page_id == P.page_id, PC.group_key == P.group_key,
        or_(PC.code == int(digits),
            and_(P.option_no.isnot(None), func.concat(cast(PC.code, Text), cast(P.option_no, Text)) == digits)),
    ))
    return or_(by_words, by_code)


def _scope(db: Session, page_id: uuid.UUID, *, selling: str, term: str | None):
    clauses = [P.page_id == page_id]
    for extra in (selling_clause(selling), search_clause(term)):
        if extra is not None:
            clauses.append(extra)
    return and_(*clauses)


def list_groups(db: Session, page_id: uuid.UUID, params: ListParams, *, selling: str = "all"):
    """(page of group keys, total products) for the search / selling filter / sort."""
    if selling not in SELLING:
        raise HTTPException(status_code=422, detail=f"Unsupported selling filter '{selling}'.")
    key = params.sort or "created_at"
    gk = group_key()
    sorts = {
        "created_at": func.max(P.created_at),
        "name": func.min(func.lower(func.coalesce(P.base_name, P.product_name))),
        "price": func.min(P.price),
        "stock": func.sum(P.stock),
    }
    if key not in sorts:
        raise HTTPException(status_code=422, detail=f"Unsupported sort field '{key}'. Allowed: {', '.join(GROUP_SORTS)}.")
    direction = (params.order or ("asc" if key == "name" else "desc"))
    order = sorts[key].asc() if direction == "asc" else sorts[key].desc()
    q = (db.query(gk.label("gk"))
         .filter(_scope(db, page_id, selling=selling, term=params.q))
         .group_by(gk)
         .order_by(order.nulls_last(), gk))
    rows, total = paginate(q, params)
    return [r.gk for r in rows], total


def rows_for_groups(db: Session, page_id: uuid.UUID, keys: list[str]) -> list[models.Product]:
    """EVERY option row of these products (a product action, like hold or delete, acts on all of them),
    options in order. The selling filter only decides which products are listed, not which options exist."""
    if not keys:
        return []
    return (db.query(P).filter(P.page_id == page_id, group_key().in_(keys))
            .order_by(P.option_no.asc().nulls_last(), P.created_at, P.id).all())


def passes_selling(row, selling: str) -> bool:
    """Python twin of `selling_clause` for a row already loaded (flags the options of a listed product)."""
    if selling == "hold":
        return (row.sale_status or "continue") == "hold"
    if selling == "continue":
        return (row.sale_status or "continue") != "hold"
    if selling == "out":
        return row.stock == 0
    return True


def counts(db: Session, page_id: uuid.UUID) -> dict:
    """Products (a product with all its options counted once) per selling state, ignoring any search."""
    gk = group_key()
    out = lambda cond: func.count(func.distinct(gk)).filter(cond)   # noqa: E731
    row = db.query(
        func.count(func.distinct(gk)),
        out(P.review_status == "live"),
        out(P.sale_status != "hold"),
        out(P.sale_status == "hold"),
        out(P.stock == 0),
    ).filter(P.page_id == page_id).one()
    total, live, cont, hold, out_of_stock = (int(v or 0) for v in row)
    return {"total": total, "live": live, "continue": cont, "hold": hold, "out": out_of_stock}


# ── Admin product review: submissions awaiting approval, one entry per product ──────────────────────────────

def _review_key():
    """The product a submitted row belongs to: its group_key, or `id:<id>` for a plain product (the form the
    group approve / reject endpoints take)."""
    return func.coalesce(P.group_key, func.concat("id:", cast(P.id, Text)))


def _submitted(page_id: uuid.UUID | None, term: str | None):
    clauses = [P.review_status == "submitted"]
    if page_id is not None:
        clauses.append(P.page_id == page_id)
    word = search_words(term)
    if word:
        text = func.lower(
            func.coalesce(P.product_name, "") + " " + func.coalesce(P.base_name, "") + " "
            + func.coalesce(P.category, "") + " " + func.coalesce(P.description, "")
        )
        clauses.extend(text.like(_contains_pattern(w), escape="\\") for w in word)
    return and_(*clauses)


def review_group_page(db: Session, params: ListParams, *, page_id: uuid.UUID | None = None):
    """(page of (page_id, group key) pairs awaiting review, total products), newest activity first."""
    key = _review_key()
    q = (db.query(P.page_id.label("page_id"), key.label("gk"))
         .filter(_submitted(page_id, params.q))
         .group_by(P.page_id, key)
         .order_by(func.max(P.updated_at).desc(), key))
    rows, total = paginate(q, params)
    return [(r.page_id, r.gk) for r in rows], total


def review_group_rows(db: Session, pairs: list[tuple]) -> list[models.Product]:
    """The submitted option rows of these (page_id, group key) products, oldest first."""
    if not pairs:
        return []
    from sqlalchemy import tuple_  # noqa: PLC0415
    return (db.query(P).filter(P.review_status == "submitted", tuple_(P.page_id, _review_key()).in_(pairs))
            .order_by(P.created_at, P.id).all())


def review_totals(db: Session, page_id: uuid.UUID | None = None) -> dict:
    """Products awaiting review (for one page, or all) and how many pages have any."""
    key = _review_key()
    products = (db.query(P.page_id, key).filter(_submitted(page_id, None)).distinct().count())
    pages = db.query(func.count(func.distinct(P.page_id))).filter(P.review_status == "submitted").scalar() or 0
    return {"total_pending": int(products), "pages_with_pending": int(pages)}


def review_pages(db: Session, params: ListParams):
    """(page of Pages with pending submissions {page_id, page_name, page_username, pending}, total Pages)."""
    key = _review_key()
    pending = func.count(func.distinct(key)).label("pending")
    q = (db.query(models.Page.id.label("page_id"), models.Page.page_name, models.Page.page_username, pending)
         .join(P, P.page_id == models.Page.id).filter(P.review_status == "submitted"))
    word = search_words(params.q)
    for w in word:
        pat = _contains_pattern(w)
        q = q.filter(or_(func.lower(func.coalesce(models.Page.page_name, "")).like(pat, escape="\\"),
                         func.lower(models.Page.page_username).like(pat, escape="\\")))
    q = q.group_by(models.Page.id).order_by(models.Page.page_name.asc().nulls_last(), models.Page.id)
    return paginate(q, params)


def submitted_ids(db: Session, page_id: uuid.UUID, term: str | None) -> list[uuid.UUID]:
    """Ids of every submitted row of a page that matches the search: what "approve all" acts on."""
    return [r[0] for r in db.query(P.id).filter(_submitted(page_id, term)).order_by(P.created_at, P.id).all()]


# ── Page owner upload queue: products not live yet, one entry per product ───────────────────────────────────

HOLDS_SLOT = ("submitted", "processing", "live", "failed")
QUEUE_STATUSES = ("pending", "submitted", "processing", "rejected", "failed")
_LEAD_RANK = {"rejected": 0, "failed": 1, "pending": 2, "submitted": 3, "processing": 4}


def _queue_scope(page_id: uuid.UUID, term: str | None, status: str | None):
    clauses = [P.page_id == page_id, P.review_status != "live"]
    if status in QUEUE_STATUSES:
        clauses.append(P.review_status == status)
    extra = search_clause(term)
    if extra is not None:
        clauses.append(extra)
    return and_(*clauses)


def queue_group_page(db: Session, page_id: uuid.UUID, params: ListParams, status: str | None = None):
    """(page of group keys, total products): products with a row that is not live (optionally a row in `status`),
    the ones that need the owner first (rejected, failed, pending ...), then by name."""
    from sqlalchemy import case  # noqa: PLC0415
    gk = group_key()
    lead = func.min(case(_LEAD_RANK, value=cast(P.review_status, Text), else_=9))
    name = func.min(func.lower(func.coalesce(P.base_name, P.product_name)))
    q = (db.query(gk.label("gk")).filter(_queue_scope(page_id, params.q, status))
         .group_by(gk).order_by(lead, name, gk))
    rows, total = paginate(q, params)
    return [r.gk for r in rows], total


def queue_counts(db: Session, page_id: uuid.UUID) -> dict:
    """Products per status in the queue (a product counts once per status it has a row in), ignoring any search."""
    gk = group_key()
    rows = (db.query(cast(P.review_status, Text), func.count(func.distinct(gk)))
            .filter(P.page_id == page_id, P.review_status != "live").group_by(cast(P.review_status, Text)).all())
    out = {s: 0 for s in QUEUE_STATUSES}
    out.update({str(s): int(n) for s, n in rows})
    out["all"] = int(db.query(func.count(func.distinct(gk)))
                     .filter(P.page_id == page_id, P.review_status != "live").scalar() or 0)
    return out


def queue_slots(db: Session, page_id: uuid.UUID) -> dict:
    """Plan slot use for the queue header: products holding a slot, products on the list, products waiting to be sent
    that need a new slot (a pending variant of a product already sent needs none)."""
    gk = group_key()
    holding = select(gk).where(P.page_id == page_id, cast(P.review_status, Text).in_(HOLDS_SLOT))
    return {
        "occupied": int(db.query(func.count(func.distinct(gk)))
                        .filter(P.page_id == page_id, cast(P.review_status, Text).in_(HOLDS_SLOT)).scalar() or 0),
        "listed": int(db.query(func.count(func.distinct(gk)))
                      .filter(P.page_id == page_id, cast(P.review_status, Text).in_(("pending",) + HOLDS_SLOT)).scalar() or 0),
        "waiting": int(db.query(func.count(func.distinct(gk)))
                       .filter(P.page_id == page_id, P.review_status == "pending", gk.notin_(holding)).scalar() or 0),
    }


def pending_ids(db: Session, page_id: uuid.UUID) -> list[uuid.UUID]:
    """Every pending option row of the page (what 'Send all for review' sends)."""
    return [r.id for r in db.query(P.id).filter(P.page_id == page_id, P.review_status == "pending").all()]


def _norm_name(name: str | None) -> str:
    return re.sub(r"[^a-z0-9ঀ-৿]+", "", (name or "").lower())


def _distance(a: str, b: str) -> int:
    if abs(len(a) - len(b)) > 2:
        return 3
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        last, prev[0] = prev[0], i
        for j in range(1, len(b) + 1):
            cur = prev[j]
            prev[j] = min(prev[j] + 1, prev[j - 1] + 1, last + (a[i - 1] != b[j - 1]))
            last = cur
    return prev[len(b)]


def look_alikes(db: Session, page_id: uuid.UUID, keys: list[str]) -> dict:
    """{group key: name of a different product whose name is almost the same} for the shown products only: a likely
    misspelling. The smaller product points at the bigger one (the misspelling is usually the odd one out)."""
    if not keys:
        return {}
    gk = group_key()
    every = (db.query(gk.label("gk"), func.min(func.coalesce(P.base_name, P.product_name)).label("name"),
                      func.count(P.id).label("n"))
             .filter(P.page_id == page_id).group_by(gk).all())
    named = [(r.gk, r.name, _norm_name(r.name), r.n) for r in every]
    named = [x for x in named if len(x[2]) >= 4]
    shown = set(keys)
    out = {}
    for key, _name, n_a, count_a in named:
        if key not in shown:
            continue
        for other_key, other_name, n_b, count_b in named:
            if other_key == key:
                continue
            if n_a == n_b or _distance(n_a, n_b) <= 2:
                if count_a < count_b or (count_a == count_b and key > other_key):
                    out[key] = other_name
    return out
