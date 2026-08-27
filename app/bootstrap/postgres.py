"""Postgres extensions + non-native indexes.

Two entry points:
  - enable_extensions(engine): called BEFORE Base.metadata.create_all()
    because some columns declare vector(...) types that depend on pgvector.
  - create_indexes(engine): called AFTER create_all() so the target tables
    exist. HNSW / GIN / trigram indexes SQLAlchemy models don't express.

Both are idempotent — safe to run on every startup.
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Engine


def enable_extensions(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))


def create_indexes(engine: Engine) -> None:
    """Indexes SQLAlchemy models can't declare natively:
      - HNSW on the three adaptive vector columns (cosine ops)
      - GIN trigram on lower(product_name) for Layer 2 fuzzy match
      - GIN trigram on seed_phrases.phrase for the intent-seed fuzzy layer
      - GIN full-text on semantic_text for Layer 2.5 keyword search
    """
    statements = [
        # HNSW — vector cosine ops matches L2-normalized text-embedding-3-small.
        "CREATE INDEX IF NOT EXISTS idx_products_vec_identity "
        "ON products USING hnsw (vec_identity vector_cosine_ops) "
        "WITH (m = 16, ef_construction = 64)",
        "CREATE INDEX IF NOT EXISTS idx_products_vec_semantic "
        "ON products USING hnsw (vec_semantic vector_cosine_ops) "
        "WITH (m = 16, ef_construction = 64)",
        "CREATE INDEX IF NOT EXISTS idx_products_vec_full "
        "ON products USING hnsw (vec_full vector_cosine_ops) "
        "WITH (m = 16, ef_construction = 64)",
        # Trigram indexes (name search + intent seed phrases).
        "CREATE INDEX IF NOT EXISTS ix_products_name_trgm "
        "ON products USING gin (lower(product_name) gin_trgm_ops)",
        "CREATE INDEX IF NOT EXISTS ix_seedphrase_phrase_trgm "
        "ON seed_phrases USING gin (phrase gin_trgm_ops)",
        # Full-text on the adaptive semantic_text column (Layer 2.5).
        "CREATE INDEX IF NOT EXISTS idx_products_semantic_text_gin "
        "ON products USING gin (to_tsvector('simple', COALESCE(semantic_text, '')))",
        # GIN array index on product_type_synonyms for Layer 0 type-identity lookup.
        # Enables: product_type_synonyms && ARRAY['chocolate','চকোলেট'] in < 5ms.
        "CREATE INDEX IF NOT EXISTS idx_products_type_synonyms_gin "
        "ON products USING gin (product_type_synonyms)",
        # A2 — functional indexes on JSONB name variants for Layer 1 exact
        # match on Bangla-script and Banglish forms of the product name.
        # No schema change; enrichment populates the JSONB keys.
        "CREATE INDEX IF NOT EXISTS ix_products_name_bn_lower "
        "ON products (LOWER(enriched_metadata->>'name_bn')) "
        "WHERE enriched_metadata ? 'name_bn'",
        "CREATE INDEX IF NOT EXISTS ix_products_name_banglish_lower "
        "ON products (LOWER(enriched_metadata->>'name_banglish')) "
        "WHERE enriched_metadata ? 'name_banglish'",
    ]
    with engine.begin() as conn:
        for stmt in statements:
            try:
                conn.execute(text(stmt))
            except Exception as exc:  # noqa: BLE001
                # HNSW needs pgvector >= 0.5. Log but don't crash startup.
                print(f"[bootstrap.postgres] index skipped: {exc}")
