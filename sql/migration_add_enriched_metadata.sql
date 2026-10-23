-- SQL Migration: Add enriched_metadata JSONB column to products table
-- Purpose: Store pre-embedding semantic enrichment from PAID OpenAI GPT-4o
-- Date: 2026-07-18
-- Status: Safe to run on existing tables with data

-- ============================================================================
-- STEP 1: Add enriched_metadata JSONB column (if not already present)
-- ============================================================================

ALTER TABLE products
ADD COLUMN IF NOT EXISTS enriched_metadata JSONB DEFAULT '{}';

COMMENT ON COLUMN products.enriched_metadata IS
'JSONB storage for semantic enrichment from PAID OpenAI GPT-4o. Structure:
{
  "synonyms": ["array of alternative names"],
  "english_translations": ["English versions"],
  "bengali_translations": ["Bengali versions"],
  "banglish_phonetic": ["phonetic variants"],
  "category_aliases": ["alternative category names"],
  "keywords": ["searchable terms from description"],
  "use_cases": ["common use cases"],
  "language_detected": "bengali|english|banglish|mixed"
}';

-- ============================================================================
-- STEP 2: Add index on enriched_metadata for JSONB queries (optional but recommended)
-- ============================================================================

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_products_enriched_metadata
    ON products USING gin(enriched_metadata);

-- ============================================================================
-- STEP 3: Backfill enriched_metadata with empty defaults (safe operation)
-- ============================================================================

UPDATE products
SET enriched_metadata = '{
  "synonyms": [],
  "english_translations": [],
  "bengali_translations": [],
  "banglish_phonetic": [],
  "category_aliases": [],
  "keywords": [],
  "use_cases": [],
  "language_detected": "unknown"
}'
WHERE enriched_metadata = '{}' OR enriched_metadata IS NULL;

-- ============================================================================
-- STEP 4: Verify migration
-- ============================================================================

-- Check enriched_metadata column exists and has correct type
SELECT
    column_name,
    data_type,
    is_nullable,
    column_default
FROM information_schema.columns
WHERE table_name = 'products' AND column_name = 'enriched_metadata';

-- Sample: Verify a few products have the structure
SELECT
    id,
    product_name,
    enriched_metadata->>'language_detected' as language_detected,
    jsonb_array_length(enriched_metadata->'keywords') as keyword_count
FROM products
LIMIT 5;

-- ============================================================================
-- ROLLBACK (if needed): Remove enriched_metadata column
-- ============================================================================
-- ALTER TABLE products DROP COLUMN IF EXISTS enriched_metadata CASCADE;
