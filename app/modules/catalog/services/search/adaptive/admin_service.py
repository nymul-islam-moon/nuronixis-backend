"""Admin service for adaptive-pipeline operations.

Two entry points:
    get_overview(db, page_id) -> dict          # tier/status counts + cache stats
    reprocess_products(db, ...)  -> dict           # re-run pipeline on selected rows

Reprocess re-enriches live products with the SAME code as an approval
(product_upload_enrichment.enrich_group, refresh_live=True): one AI call per product, the product
profile, the vectors. Existing products move onto new enrichment logic without a re-upload.
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.modules.catalog.repositories import adaptive_repo
from app.modules.catalog.services.search.adaptive import query_expansion


def get_overview(db: Session, page_id: uuid.UUID | None = None) -> dict[str, Any]:
    return {
        "scope": {"page_id": str(page_id) if page_id else "all-pages"},
        "counts_by_tier": adaptive_repo.counts_by_tier(db, page_id),
        "counts_by_status": adaptive_repo.counts_by_status(db, page_id),
        "query_expansion_cache": query_expansion.cache_stats(),
    }


def reprocess_products(
    db: Session,
    *,
    page_id: uuid.UUID | None = None,
    product_ids: list[uuid.UUID] | None = None,
    status: str | None = None,
    tier: str | None = None,
    include_unprocessed: bool = True,
    limit: int = 100,
) -> dict[str, Any]:
    """Re-run classify -> normalize -> embed on selected products and
    overwrite their adaptive columns in place.

    Selection precedence: explicit product_ids beats status/tier/include_unprocessed.
    A hard `limit` (default 100) prevents accidental catalog-wide reprocess
    without the admin explicitly bumping it.
    """
    products = adaptive_repo.select_for_reprocess(
        db,
        page_id=page_id,
        product_ids=product_ids,
        status=status,
        tier=tier,
        include_unprocessed=include_unprocessed,
        limit=limit,
    )
    if not products:
        return {"selected": 0, "updated": 0, "failed": 0, "results": []}

    from app.constants import ReviewStatus
    from app.modules.catalog.services import product_upload_enrichment

    # One enrichment per product (all its variant rows together), with the same code as an approval.
    groups: dict[tuple, list] = {}
    skipped: list[dict[str, Any]] = []
    for p in products:
        if p.review_status != ReviewStatus.LIVE:
            skipped.append({"product_id": str(p.id), "product_name": p.product_name, "status": "skipped",
                            "notes": [f"only live products are re-enriched here (this one is {p.review_status})"]})
            continue
        groups.setdefault((p.page_id, p.group_key or str(p.id)), []).append(p.id)

    updated = failed = 0
    per_product: list[dict[str, Any]] = list(skipped)
    for ids in groups.values():
        done = product_upload_enrichment.enrich_group(db, ids, refresh_live=True)
        ok = {r.id for r in done}
        for pid in ids:
            row = next((p for p in products if p.id == pid), None)
            status = "ok" if pid in ok else "failed"
            updated += status == "ok"
            failed += status == "failed"
            per_product.append({"product_id": str(pid), "product_name": row.product_name if row else "",
                                "status": status})

    return {
        "selected": len(products),
        "updated": updated,
        "failed": failed,
        "results": per_product,
    }


def clear_query_expansion_cache() -> int:
    return query_expansion.clear_cache()
