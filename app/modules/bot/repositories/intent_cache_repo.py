"""Repository for IntentCache (Table 2) + UnrecognizedQuery (Part 4).

Owns every SQL touch for the two conversation-engine cache tables:

  * IntentCache      — exact-string cache + pgvector cosine-similarity cache
                       of non-product intents (Stages 0 and 1 of classify_intent).
  * UnrecognizedQuery — single-word garbage cache (Stage 1.5).

The service (`app.modules.bot.services.intent`) still owns cache-write policy
(which intents get cached, when to skip on IntegrityError, threshold tuning);
this module only executes the queries."""
from __future__ import annotations

from typing import Optional

from sqlalchemy.orm import Session

from app import models


# ─── IntentCache ─────────────────────────────────────────────────────────────

def get_by_query_text(db: Session, normalized: str) -> Optional[models.IntentCache]:
    return (
        db.query(models.IntentCache)
        .filter(models.IntentCache.query_text == normalized)
        .first()
    )


def find_closest_non_product(
    db: Session, query_vector: list[float]
) -> Optional[tuple[models.IntentCache, float]]:
    """Return (row, cosine_distance) for the nearest cached NON-product-search
    intent. No vector index on IntentCache.query_embedding — same as
    products.embedding elsewhere; sequential scan is fine while the table stays
    small."""
    distance = models.IntentCache.query_embedding.cosine_distance(query_vector)
    row = (
        db.query(models.IntentCache, distance.label("dist"))
        .filter(models.IntentCache.intent != "product_search")
        .order_by(distance.asc())
        .first()
    )
    if row is None:
        return None
    cached, dist = row
    return cached, float(dist)


def count(db: Session) -> int:
    return db.query(models.IntentCache).count()


def list_stale_ids(
    db: Session, cutoff, batch_size: int
) -> list:
    """IDs of rows older than cutoff, lowest hit_count first — bounded."""
    return [
        row.id for row in (
            db.query(models.IntentCache.id)
            .filter(models.IntentCache.last_used_at < cutoff)
            .order_by(models.IntentCache.hit_count.asc())
            .limit(batch_size)
            .all()
        )
    ]


def delete_by_ids(db: Session, ids: list) -> None:
    db.query(models.IntentCache).filter(
        models.IntentCache.id.in_(ids)
    ).delete(synchronize_session=False)


# ─── UnrecognizedQuery ───────────────────────────────────────────────────────

def get_unrecognized_by_query_text(
    db: Session, normalized: str
) -> Optional[models.UnrecognizedQuery]:
    return (
        db.query(models.UnrecognizedQuery)
        .filter(models.UnrecognizedQuery.query_text == normalized)
        .first()
    )
