-- Production PostgreSQL Schema for Hybrid Search & Transactional Inventory
-- Includes pgvector configuration, indexing strategy, and transaction isolation setup

-- ============================================================================
-- PREREQUISITES
-- ============================================================================
-- Ensure extensions are loaded BEFORE creating tables

CREATE EXTENSION IF NOT EXISTS vector;      -- pgvector for dense embeddings
CREATE EXTENSION IF NOT EXISTS pg_trgm;     -- trigram similarity for fuzzy matching
CREATE EXTENSION IF NOT EXISTS unaccent;    -- Unicode normalization (optional)


-- ============================================================================
-- PRODUCTS TABLE: Enhanced with 3072-dim embeddings and enriched metadata
-- ============================================================================

CREATE TABLE IF NOT EXISTS products (
    -- Primary Key
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    -- Foreign Key
    customer_id UUID NOT NULL REFERENCES customers(id) ON DELETE CASCADE,

    -- ===== CATALOG FIELDS (Source of Truth, Never Modified by LLM) =====
    product_name TEXT NOT NULL,              -- Original product name (casing preserved)
    category TEXT NOT NULL,                   -- Original category (casing preserved)
    price NUMERIC NOT NULL CHECK (price >= 0),
    discount_price NUMERIC CHECK (discount_price IS NULL OR discount_price > 0),
    stock INTEGER NOT NULL DEFAULT 0 CHECK (stock >= 0),  -- Subject to pessimistic locking
    description TEXT NOT NULL,                -- Original product description
    post_link TEXT NOT NULL,                  -- Social media link

    -- ===== ENRICHMENT FIELDS (LLM-Generated) =====
    search_text TEXT NOT NULL,                -- Bilingual enriched text for full-text search
    embedding vector(3072) NOT NULL,          -- 3072-dim dense vector (OpenAI text-embedding-3-large)
    enriched_metadata JSONB DEFAULT '{}',     -- Semantic synonyms, translations, variants

    -- ===== FLEXIBLE STORAGE =====
    attributes JSONB DEFAULT '{}',            -- Extra CSV columns

    -- ===== SYSTEM FIELDS =====
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP
);

-- ============================================================================
-- INDEXES: Strategic index placement for hybrid search & inventory
-- ============================================================================

-- B-tree indexes for standard filtering & customer isolation
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_products_customer_id
    ON products(customer_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_products_category
    ON products(customer_id, category);
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_products_created_at
    ON products(created_at DESC);

-- GIN Trigram Index for fuzzy matching (Layer 2, fallback)
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_products_name_trgm
    ON products USING gin(product_name gin_trgm_ops);

-- GIN Full-Text Search Index (Layer 2.5, sparse search via RRF)
-- Uses English stemming; update language as needed for your primary language
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_products_search_text_gin
    ON products USING gin(to_tsvector('english', search_text));

-- pgvector HNSW Index for semantic search (Layer 3 dense search via RRF)
-- HNSW provides approximate nearest neighbor search with configurable recall/latency tradeoff
-- m=16 (default): neighbors per node (higher = more connections, slower build, better recall)
-- ef_construction=64 (default): search width during construction
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_products_embedding_hnsw
    ON products USING hnsw(embedding vector_cosine_ops);

-- Optional: Analytical queries on enriched_metadata (GIN index for JSONB)
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_products_enriched_metadata
    ON products USING gin(enriched_metadata);

-- ============================================================================
-- ISOLATION LEVEL & TRANSACTION SETTINGS
-- ============================================================================

-- For stock management transactions, use SERIALIZABLE isolation (pessimistic)
-- Set at session level when executing order confirmations:
--
-- BEGIN ISOLATION LEVEL SERIALIZABLE;
--   SELECT stock FROM products WHERE id = ? FOR UPDATE;
--   -- ... validate & update ...
-- COMMIT;
--
-- OR use PostgreSQL's default READ COMMITTED with explicit row locks:
--
-- BEGIN;
--   SELECT stock FROM products WHERE id = ? FOR UPDATE;  -- Pessimistic lock
--   IF stock >= required THEN
--     UPDATE products SET stock = stock - ? WHERE id = ?;
--   ELSE
--     ROLLBACK;
--   END IF;
-- COMMIT;

-- ============================================================================
-- SAMPLE QUERIES FOR HYBRID SEARCH
-- ============================================================================

-- Query 1: Sparse Search (Full-Text via tsvector)
-- Cost: ~50ms, 0 API calls
-- Used in parallel with Query 2
--
-- SELECT id, product_name, category, price, stock, relevance_score
-- FROM (
--     SELECT
--         id, product_name, category, price, stock,
--         ts_rank(to_tsvector('english', search_text),
--                 plainto_tsquery('english', 'rice')) as relevance_score
--     FROM products
--     WHERE customer_id = $1
--       AND to_tsvector('english', search_text) @@ plainto_tsquery('english', 'rice')
-- ) ranked
-- ORDER BY relevance_score DESC
-- LIMIT 5;


-- Query 2: Dense Search (pgvector cosine distance)
-- Cost: ~1s (OpenAI embedding) + 50ms (DB), 1 API call
-- Used in parallel with Query 1
-- Assumes query vector already computed by OpenAI API (3072-dim)
--
-- SELECT
--     id, product_name, category, price, stock,
--     1.0 - (embedding <=> $1::vector) as relevance_score
-- FROM products
-- WHERE customer_id = $2
-- ORDER BY embedding <=> $1::vector
-- LIMIT 5;


-- Query 3: RRF Fusion (Application-Level, Python)
-- See hybrid_search.py: _compute_rrf_scores() and _merge_results_by_rrf()
-- Formula: RRF_Score(d) = Σ 1 / (60 + rank_in_list)


-- Query 4: Lock Acquisition for Stock Management (Pessimistic)
-- Cost: 1-2ms per row
--
-- BEGIN;
-- SELECT stock FROM products WHERE id = $1 FOR UPDATE;
-- -- Check stock >= ordered_quantity
-- -- If OK: UPDATE stock
-- -- If NOT: ROLLBACK
-- COMMIT;


-- Query 5: Batch Lock Acquisition (Multiple Items)
-- Ordered by product_id to prevent deadlock
--
-- BEGIN;
-- SELECT id, stock FROM products
-- WHERE id IN ($1, $2, $3)
--   AND customer_id = $4
-- ORDER BY id
-- FOR UPDATE;
-- -- Validate all items
-- -- Update all items
-- COMMIT;

-- ============================================================================
-- MONITORING QUERIES
-- ============================================================================

-- Check index usage (for optimization)
-- SELECT schemaname, tablename, indexname, idx_scan, idx_tup_read, idx_tup_fetch
-- FROM pg_stat_user_indexes
-- WHERE tablename = 'products'
-- ORDER BY idx_scan DESC;

-- Check active locks (for debugging stock management)
-- SELECT * FROM pg_locks
-- WHERE locktype = 'tuple' AND NOT granted
-- ORDER BY granted;

-- Check table size & bloat
-- SELECT
--     pg_size_pretty(pg_total_relation_size('products')) as total_size,
--     pg_size_pretty(pg_relation_size('products')) as table_size,
--     pg_size_pretty(pg_indexes_size('products')) as indexes_size;

-- Check vector index health
-- SELECT * FROM pg_stat_user_indexes
-- WHERE indexname LIKE '%embedding%';

-- ============================================================================
-- MAINTENANCE PROCEDURES
-- ============================================================================

-- VACUUM (reclaim space, update statistics)
-- VACUUM ANALYZE products;

-- REINDEX (rebuild indexes if corrupted)
-- REINDEX TABLE CONCURRENTLY products;

-- Update pgvector HNSW index parameters (if needed for performance tuning)
-- ALTER INDEX idx_products_embedding_hnsw SET (m = 32, ef_construction = 128);

-- ============================================================================
-- MIGRATION: Upgrading from 1536-dim to 3072-dim embeddings
-- ============================================================================

-- Step 1: Backup current embeddings (if needed)
-- CREATE TABLE products_backup AS SELECT * FROM products;

-- Step 2: Update column type (requires pg_vector >= 0.2.4)
-- ALTER TABLE products ALTER COLUMN embedding TYPE vector(3072);

-- Step 3: Regenerate embeddings with OpenAI text-embedding-3-large
-- (Done via Python batch process in app/ingest.py)

-- Step 4: Rebuild HNSW index
-- DROP INDEX CONCURRENTLY IF EXISTS idx_products_embedding_hnsw;
-- CREATE INDEX CONCURRENTLY idx_products_embedding_hnsw
--     ON products USING hnsw(embedding vector_cosine_ops);

-- Step 5: Verify new embeddings
-- SELECT id, product_name, array_length(embedding, 1) as embedding_dims
-- FROM products
-- LIMIT 5;
-- -- Should show: embedding_dims = 3072

-- ============================================================================
-- PERFORMANCE TUNING PARAMETERS (PostgreSQL postgresql.conf)
-- ============================================================================

-- For high-concurrency environment (many simultaneous orders):

-- Increase effective cache size (allows larger index buffers)
-- effective_cache_size = '16GB'  (or 25-50% of available RAM)

-- Increase shared buffers (for index caching)
-- shared_buffers = '4GB'  (or 25% of available RAM)

-- Increase work_mem (for sorting/merging during query execution)
-- work_mem = '256MB'  (or more for analytical queries)

-- Increase maintenance_work_mem (for index building)
-- maintenance_work_mem = '1GB'

-- Enable parallelization for large scans
-- max_parallel_workers = 8
-- max_parallel_workers_per_gather = 4

-- Tune random page cost (if using SSD)
-- random_page_cost = 1.1  (default is 4.0 for HDD)

-- ============================================================================
-- BACKUP & DISASTER RECOVERY
-- ============================================================================

-- Backup products table with embeddings
-- pg_dump --table=public.products --format=custom mydb > products_backup.dump

-- Restore from backup
-- pg_restore --table=public.products --format=custom --dbname=mydb products_backup.dump

-- Backup only schema (no data)
-- pg_dump --schema-only --table=public.products mydb > products_schema.sql

-- ============================================================================
-- END OF SCHEMA
-- ============================================================================
