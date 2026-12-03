"""Standard server-side list contract: one parameter set, one search, one sort, one paginate.

Every list endpoint takes `?offset&limit&q&sort&order` (plus its own filters) and answers
with `paginated(...)` from api_response: `data.items` + `data.pagination`.

    @router.get("", response_model=ApiResponse)
    def list_things(params: ListParams = Depends(list_params), db: Session = Depends(get_db)):
        rows, total = thing_repo.list_page(db, params)
        return paginated([...], total, params.offset, params.limit, "Things retrieved.")

and in the repository:

    q = db.query(models.Thing).filter(models.Thing.page_id == page_id)
    q = search(q, params.q, models.Thing.name)
    q = sorted_by(q, params, SORTS, default="created_at", tiebreak=models.Thing.id)
    return paginate(q, params)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from fastapi import HTTPException, Query
from sqlalchemy import asc, desc, func, or_
from sqlalchemy.orm import Query as SAQuery

DEFAULT_LIMIT = 20
MAX_LIMIT = 100            # the page-size choices in the UI are 20 / 50 / 100
MAX_OFFSET = 100_000       # deep paging is a scraping pattern, not a UI one
MAX_SEARCH_LEN = 100


@dataclass(frozen=True)
class ListParams:
    offset: int = 0
    limit: int = DEFAULT_LIMIT
    q: str | None = None
    sort: str | None = None
    order: str | None = None      # None = the endpoint's default direction


def list_params(
    offset: int = Query(0, ge=0, le=MAX_OFFSET),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    q: str | None = Query(None, max_length=MAX_SEARCH_LEN),
    sort: str | None = Query(None, max_length=40),
    order: str | None = Query(None, pattern="^(asc|desc)$"),
) -> ListParams:
    """FastAPI dependency: the one place list query-string values are validated."""
    term = (q or "").strip()
    return ListParams(offset=offset, limit=limit, q=term or None, sort=sort, order=order)


def _contains_pattern(term: str) -> str:
    escaped = term.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def search(query: SAQuery, term: str | None, *columns: Any) -> SAQuery:
    """Keep rows where any text `column` contains `term`, ignoring case.

    Matches `lower(column) LIKE '%term%'` so the `lower(...) gin_trgm_ops` indexes created in
    app/bootstrap/postgres.py are used. `%` and `_` typed by the user are matched literally.
    """
    if not term or not columns:
        return query
    pattern = _contains_pattern(term)
    return query.filter(or_(*[func.lower(c).like(pattern, escape="\\") for c in columns]))


def sorted_by(
    query: SAQuery,
    params: ListParams,
    allowed: Mapping[str, Any],
    default: str,
    tiebreak: Any,
    default_order: str = "desc",
) -> SAQuery:
    """Order by `params.sort` if it is in `allowed`, else 422. `tiebreak` (a unique column,
    usually the id) keeps pages stable: without it rows with equal sort values can repeat
    or vanish between page 1 and page 2."""
    key = params.sort or default
    column = allowed.get(key)
    if column is None:
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported sort field '{key}'. Allowed: {', '.join(sorted(allowed))}.",
        )
    direction = asc if (params.order or default_order) == "asc" else desc
    return query.order_by(direction(column).nulls_last(), tiebreak)


def paginate(query: SAQuery, params: ListParams) -> tuple[list, int]:
    """Return (rows of the requested page, total rows matching the query).

    The COUNT is skipped whenever the page itself already proves the total (a short last page,
    or a small table on its first page), so small lists cost one query instead of two.
    The query must not join in a way that duplicates rows.
    """
    rows = query.offset(params.offset).limit(params.limit).all()
    if len(rows) < params.limit and (rows or params.offset == 0):
        return rows, params.offset + len(rows)
    return rows, query.order_by(None).count()
