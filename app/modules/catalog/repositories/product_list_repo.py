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
