-- Migration: Simplify product upload system
-- Drops product_uploads staging table; products go directly into products table.
-- Status flow: pending → requested → live / rejected
-- Run once against production. Idempotent via IF NOT EXISTS / IF EXISTS guards.

-- 1. Add review_status and rejection_reason to products table
ALTER TABLE products ADD COLUMN IF NOT EXISTS review_status VARCHAR(32) NOT NULL DEFAULT 'pending';
ALTER TABLE products ADD COLUMN IF NOT EXISTS rejection_reason TEXT;
CREATE INDEX IF NOT EXISTS ix_products_review_status ON products(review_status);

-- 2. Mark already-enriched products as live
UPDATE products SET review_status = 'live' WHERE normalization_status = 'ok' AND review_status = 'pending';

-- 3. Remove FK from failed_products.upload_id → product_uploads.id
--    (upload_id column stays; it will be repurposed to store product_id going forward)
ALTER TABLE failed_products DROP CONSTRAINT IF EXISTS failed_products_upload_id_fkey;

-- 4. Drop the product_uploads staging table (CASCADE removes dependent FK constraints)
DROP TABLE IF EXISTS product_uploads CASCADE;
