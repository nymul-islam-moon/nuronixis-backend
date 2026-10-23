"""Admin service for adaptive-pipeline operations.

Two entry points:
    get_overview(db, page_id) -> dict          # tier/status counts + cache stats
    reprocess_products(db, ...)  -> dict           # re-run pipeline on selected rows

Reprocess uses the SAME pipeline as fresh uploads (services.adaptive.pipeline.
process_batch) so behavior stays consistent — if we tune the normalizer or
change tier thresholds, one reprocess call sweeps existing catalog entries
onto the new logic without a CSV re-upload.
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from app import models
from app.modules.catalog.repositories import adaptive_repo
from app.modules.catalog.services.search.adaptive import pipeline as adaptive_pipeline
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

    prepared = [adaptive_repo.product_to_prepared_row(p) for p in products]
    processed = adaptive_pipeline.process_batch(prepared)

    updated = 0
    failed = 0
    per_product: list[dict[str, Any]] = []
    for product, result in zip(products, processed):
        if not result.is_savable():
            failed += 1
            per_product.append({
                "product_id": str(product.id),
                "product_name": product.product_name,
                "status": "failed",
                "tier": result.tier,
                "notes": result.notes[:5],
            })
            continue

        product.normalization_tier = result.tier
        product.normalization_status = result.status
        product.identity_text = result.identity_text
        product.semantic_text = result.semantic_text
        product.full_text = result.full_text
        product.vec_identity = result.vec_identity
        product.vec_semantic = result.vec_semantic
        product.vec_full = result.vec_full
        product.enriched_metadata = result.normalized_meta
        product.product_type_synonyms = result.product_type_synonyms or []
        product.version = (product.version or 0) + 1
        db.add(product)
        updated += 1
        per_product.append({
            "product_id": str(product.id),
            "product_name": product.product_name,
            "status": result.status,
            "tier": result.tier,
        })

    db.commit()

    return {
        "selected": len(products),
        "updated": updated,
        "failed": failed,
        "results": per_product,
    }


def clear_query_expansion_cache() -> int:
    return query_expansion.clear_cache()
