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


def add_missing_columns(engine: Engine) -> None:
    """Idempotent ALTER TABLE for columns added after original create_all()
    ran on a live database. `create_all()` only creates tables — it never
    alters. This closes that gap without needing a full migration tool.

    Runs AFTER create_all() so the target tables exist. Every statement is
    guarded by `IF NOT EXISTS` (Postgres 9.6+ for columns, 12+ for
    constraints) so re-running is a no-op.
    """
    statements = [
        # Feature A — out-of-stock
        "DO $$ BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname='product_availability_state_enum') THEN "
        "CREATE TYPE product_availability_state_enum AS ENUM ('in_stock','out_of_stock','discontinued'); "
        "END IF; END $$",
        "ALTER TABLE products "
        "ADD COLUMN IF NOT EXISTS availability_state product_availability_state_enum "
        "NOT NULL DEFAULT 'in_stock'",
        "CREATE INDEX IF NOT EXISTS ix_products_availability_state "
        "ON products (availability_state)",
        "ALTER TABLE business_profiles "
        "ADD COLUMN IF NOT EXISTS restock_eta_days INTEGER",
        # Feature B — weight-based delivery
        "ALTER TABLE products ADD COLUMN IF NOT EXISTS weight_grams INTEGER",
        "ALTER TABLE business_profiles "
        "ADD COLUMN IF NOT EXISTS delivery_weight_tiers JSONB DEFAULT '[]'::jsonb",
        # Feature C — backorder + preorder line kind + order cancellation audit
        "ALTER TABLE business_profiles "
        "ADD COLUMN IF NOT EXISTS backorder_enabled BOOLEAN NOT NULL DEFAULT false",
        "ALTER TABLE business_profiles "
        "ADD COLUMN IF NOT EXISTS backorder_extra_days INTEGER NOT NULL DEFAULT 7",
        "DO $$ BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname='order_item_kind_enum') THEN "
        "CREATE TYPE order_item_kind_enum AS ENUM ('normal','preorder'); "
        "END IF; END $$",
        "ALTER TABLE order_items "
        "ADD COLUMN IF NOT EXISTS item_kind order_item_kind_enum "
        "NOT NULL DEFAULT 'normal'",
        "DO $$ BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname='order_cancelled_by_enum') THEN "
        "CREATE TYPE order_cancelled_by_enum AS ENUM ('customer','page_owner'); "
        "END IF; END $$",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMP",
        "ALTER TABLE orders "
        "ADD COLUMN IF NOT EXISTS cancelled_by order_cancelled_by_enum",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS cancel_reason TEXT",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS refundable_amount_bdt NUMERIC",
        # Feature D — order retention (admin-set per-page delivery days override)
        "ALTER TABLE page_accounts "
        "ADD COLUMN IF NOT EXISTS retention_delivery_days INTEGER",
        # order_items.order_id must cascade on parent delete so the retention
        # sweep can drop an Order row without leaving orphaned line items.
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM information_schema.table_constraints "
        "WHERE constraint_name='order_items_order_id_fkey' "
        "AND table_name='order_items') THEN "
        "ALTER TABLE order_items DROP CONSTRAINT order_items_order_id_fkey; "
        "END IF; "
        "ALTER TABLE order_items "
        "ADD CONSTRAINT order_items_order_id_fkey "
        "FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE; "
        "END $$",
    ]
    with engine.begin() as conn:
        for stmt in statements:
            try:
                conn.execute(text(stmt))
            except Exception as exc:  # noqa: BLE001
                print(f"[bootstrap.postgres] column/type skipped: {exc}")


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
