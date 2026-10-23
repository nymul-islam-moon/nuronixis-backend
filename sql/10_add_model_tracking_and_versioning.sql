-- Migration: Add model version tracking and optimistic locking
-- Date: 2026-07-19
-- Purpose: Track which LLM models were used for enrichment/embedding, add optimistic locking for stock updates,
--          and add product approval workflow (status column).
--
-- NOTE: This migration is for EXISTING databases with data. When create_all() runs on a fresh database,
-- these columns are created automatically by SQLAlchemy and populated by the ingest pipeline.
--
-- For existing products (created before this migration):
-- - llm_model_used and embedding_model_used: Set to NULL (unknown model version)
-- - version: Set to 0 (start at version 0 for optimistic locking)
-- - status: Set to 'approved' (assume existing products are already vetted and searchable)
--
-- For NEW products (after this migration):
-- - llm_model_used: Set by ingest.py to "gpt-4o"
-- - embedding_model_used: Set by ingest.py to "text-embedding-3-large"
-- - version: Set by ingest.py to 0
-- - status: Set by ingest.py to "pending_review" (must be approved by admin before search)

-- Backfill existing products with default values (assumes create_all already created the columns)
UPDATE products
SET
  llm_model_used = NULL,                    -- Unknown (created before tracking was added)
  embedding_model_used = NULL,              -- Unknown (created before tracking was added)
  version = 0,                              -- Start optimistic locking at version 0
  status = 'approved',                      -- Assume existing products are already approved
  updated_at = NOW()
WHERE
  llm_model_used IS NULL AND
  status IS NULL AND
  version IS NULL;

-- Create index on status for filtering approved products in search queries
CREATE INDEX IF NOT EXISTS idx_products_status ON products(status);

-- Verify backfill
SELECT COUNT(*) as backfilled_product_count
FROM products
WHERE status = 'approved' AND version = 0;
