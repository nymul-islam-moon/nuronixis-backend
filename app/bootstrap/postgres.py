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
        # pgcrypto provides gen_random_uuid() for the preorder-split backfill.
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))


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
        "ALTER TABLE business_profiles DROP COLUMN IF EXISTS restock_eta_days",
        # Feature B — weight-based delivery
        "ALTER TABLE products ADD COLUMN IF NOT EXISTS weight_grams INTEGER",
        "ALTER TABLE business_profiles "
        "ADD COLUMN IF NOT EXISTS delivery_weight_tiers JSONB DEFAULT '[]'::jsonb",
        # Feature C — backorder + preorder line kind + order cancellation audit
        "ALTER TABLE business_profiles "
        "ADD COLUMN IF NOT EXISTS backorder_enabled BOOLEAN NOT NULL DEFAULT false",
        "ALTER TABLE business_profiles "
        "ADD COLUMN IF NOT EXISTS backorder_extra_days INTEGER NOT NULL DEFAULT 7",
        # Preorder becomes an Order status (not a line-item kind). Add the
        # enum value; add parent_order_id on orders. The item_kind column is
        # dropped further down after the backfill copies preorder line items
        # into their own preorder Orders.
        "ALTER TYPE order_status_enum ADD VALUE IF NOT EXISTS 'preorder'",
        "ALTER TABLE orders "
        "ADD COLUMN IF NOT EXISTS parent_order_id UUID "
        "REFERENCES orders(id) ON DELETE SET NULL",
        "CREATE INDEX IF NOT EXISTS ix_orders_parent_order_id "
        "ON orders (parent_order_id)",
        # Backfill: for each preorder OrderItem, spin off a new Order (status
        # 'preorder', parent link back to the original) and move the row to it.
        # Idempotent: guarded on the item_kind column still existing.
        "DO $$ "
        "DECLARE r RECORD; new_oid UUID; "
        "BEGIN "
        "IF EXISTS (SELECT 1 FROM information_schema.columns "
        "           WHERE table_name='order_items' AND column_name='item_kind') THEN "
        "  FOR r IN "
        "    SELECT oi.id AS oi_id, oi.quantity, oi.price, "
        "           o.id AS orig_id, o.page_id, o.psid, o.customer_name, "
        "           o.customer_phone, o.district, o.upazila, o.union_area, "
        "           o.post_code, o.street_address, o.landmark, "
        "           o.payment_phone, o.payment_method "
        "    FROM order_items oi JOIN orders o ON o.id = oi.order_id "
        "    WHERE oi.item_kind = 'preorder' "
        "  LOOP "
        "    new_oid := gen_random_uuid(); "
        "    INSERT INTO orders (id, page_id, psid, customer_name, customer_phone, "
        "                        district, upazila, union_area, post_code, "
        "                        street_address, landmark, total_price, "
        "                        delivery_charge, transaction_id, payment_phone, "
        "                        payment_method, status, parent_order_id, "
        "                        created_at, updated_at) "
        "    VALUES (new_oid, r.page_id, r.psid, r.customer_name, r.customer_phone, "
        "            r.district, r.upazila, r.union_area, r.post_code, "
        "            r.street_address, r.landmark, r.quantity * r.price, 0, NULL, "
        "            r.payment_phone, r.payment_method, 'preorder', r.orig_id, "
        "            NOW(), NOW()); "
        "    UPDATE order_items SET order_id = new_oid WHERE id = r.oi_id; "
        "  END LOOP; "
        "END IF; "
        "END $$",
        "ALTER TABLE order_items DROP COLUMN IF EXISTS item_kind",
        "DROP TYPE IF EXISTS order_item_kind_enum",
        # Rename payer_phone -> payment_phone on orders + customer_checkout_info.
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_name='orders' AND column_name='payer_phone') THEN "
        "ALTER TABLE orders RENAME COLUMN payer_phone TO payment_phone; "
        "END IF; "
        "END $$",
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_name='customer_checkout_info' AND column_name='payer_phone') THEN "
        "ALTER TABLE customer_checkout_info RENAME COLUMN payer_phone TO payment_phone; "
        "END IF; "
        "END $$",
        # Order cancellation audit + retention infra dropped: cancellations
        # now happen out-of-band (phone), and 24h auto-cleanup replaces the
        # retention sweep. Delete any leftover cancelled orders + related
        # columns / types / config so the schema matches the code.
        "DELETE FROM orders WHERE status::text = 'cancelled'",
        "ALTER TABLE orders DROP COLUMN IF EXISTS cancelled_at",
        "ALTER TABLE orders DROP COLUMN IF EXISTS cancelled_by",
        "ALTER TABLE orders DROP COLUMN IF EXISTS cancel_reason",
        "ALTER TABLE orders DROP COLUMN IF EXISTS refundable_amount_bdt",
        "DROP TYPE IF EXISTS order_cancelled_by_enum",
        "ALTER TABLE conversation_sessions "
        "DROP COLUMN IF EXISTS awaiting_cancel_confirmation",
        "ALTER TABLE page_accounts DROP COLUMN IF EXISTS retention_delivery_days",
        "DELETE FROM global_config WHERE key IN ("
        "'default_retention_delivery_days','order_pending_review_days',"
        "'order_retention_buffer_days','order_cancelled_retention_days')",
        # Feature — business profile Terms & Conditions acceptance gate
        "ALTER TABLE business_profiles "
        "ADD COLUMN IF NOT EXISTS terms_accepted BOOLEAN NOT NULL DEFAULT false",
        "ALTER TABLE business_profiles "
        "ADD COLUMN IF NOT EXISTS terms_accepted_at TIMESTAMP",
        # order_items.order_id must cascade on parent delete so the 24h
        # cleanup sweep can drop an Order row without leaving orphaned rows.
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
        # ── Schema refactor: cleanup_orders → orders.cleanup_at,
        #    customer_checkout_info.order_id + contact_phone,
        #    order_status_enum shrink to 4 values.
        # Purge unmappable statuses BEFORE the enum rebuild.
        "DELETE FROM orders WHERE status::text IN ('draft','pending','rejected')",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS cleanup_at TIMESTAMP",
        "CREATE INDEX IF NOT EXISTS ix_orders_cleanup_at ON orders (cleanup_at)",
        # Backfill cleanup_at from cleanup_orders (if that table still exists).
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM information_schema.tables "
        "WHERE table_name='cleanup_orders') THEN "
        "UPDATE orders SET cleanup_at = c.clean_up_time "
        "FROM cleanup_orders c WHERE c.order_id = orders.id "
        "AND orders.cleanup_at IS NULL; "
        "END IF; "
        "END $$",
        # Safety net for any lingering orders lacking cleanup_at: give them
        # 24h from created_at.
        "UPDATE orders SET cleanup_at = created_at + INTERVAL '24 hours' "
        "WHERE cleanup_at IS NULL",
        "DROP TABLE IF EXISTS cleanup_orders",
        # customer_checkout_info: audit link + rename.
        "ALTER TABLE customer_checkout_info "
        "ADD COLUMN IF NOT EXISTS order_id UUID",
        "CREATE INDEX IF NOT EXISTS ix_customer_checkout_info_order_id "
        "ON customer_checkout_info (order_id)",
        "DO $$ BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM information_schema.table_constraints "
        "WHERE constraint_name='customer_checkout_info_order_id_fkey' "
        "AND table_name='customer_checkout_info') THEN "
        "ALTER TABLE customer_checkout_info ADD CONSTRAINT "
        "customer_checkout_info_order_id_fkey "
        "FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE SET NULL; "
        "END IF; "
        "END $$",
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_name='customer_checkout_info' AND column_name='phone') THEN "
        "ALTER TABLE customer_checkout_info RENAME COLUMN phone TO contact_phone; "
        "END IF; "
        "END $$",
        # Enum rebuild: order_status_enum → 4 values.
        "DO $$ BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM pg_enum e "
        "JOIN pg_type t ON t.oid = e.enumtypid "
        "WHERE t.typname='order_status_enum' "
        "AND e.enumlabel='awaiting_payment_correction') "
        "OR EXISTS (SELECT 1 FROM pg_enum e "
        "JOIN pg_type t ON t.oid = e.enumtypid "
        "WHERE t.typname='order_status_enum' "
        "AND e.enumlabel IN ('draft','pending','rejected')) THEN "
        "CREATE TYPE order_status_enum_new AS ENUM "
        "('awaiting_admin_review','awaiting_payment_correction',"
        "'preorder','confirmed'); "
        "ALTER TABLE orders ALTER COLUMN status DROP DEFAULT; "
        "ALTER TABLE orders ALTER COLUMN status TYPE order_status_enum_new "
        "USING status::text::order_status_enum_new; "
        "ALTER TABLE orders ALTER COLUMN status SET DEFAULT 'awaiting_admin_review'; "
        "DROP TYPE order_status_enum; "
        "ALTER TYPE order_status_enum_new RENAME TO order_status_enum; "
        "END IF; "
        "END $$",
        # ── OrderGroup refactor — schema foundation.
        # order_groups table itself is created by SQLAlchemy create_all()
        # since it's a brand-new table. Here we (a) add the section enum,
        # (b) add group_id + section columns to orders, (c) backfill
        # groups from the existing orders rows so no row is left orphaned.
        # Every statement is idempotent so re-runs are no-ops.
        "DO $$ BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname='order_section_enum') THEN "
        "CREATE TYPE order_section_enum AS ENUM ('normal','preorder'); "
        "END IF; END $$",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS group_id UUID",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS section order_section_enum",
        "CREATE INDEX IF NOT EXISTS ix_orders_group_id ON orders (group_id)",
        # FK constraint on orders.group_id — add only if missing.
        "DO $$ BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM information_schema.table_constraints "
        "WHERE constraint_name='orders_group_id_fkey' "
        "AND table_name='orders') THEN "
        "ALTER TABLE orders ADD CONSTRAINT orders_group_id_fkey "
        "FOREIGN KEY (group_id) REFERENCES order_groups(id) ON DELETE CASCADE; "
        "END IF; END $$",
        # Backfill — one group per historical checkout event.
        # Pass 1: primary orders (parent_order_id IS NULL) each get their
        # own group with the shared identity fields copied up. The primary
        # becomes a `normal` or `preorder` section depending on its status.
        # Pass 2: existing preorder children (parent_order_id IS NOT NULL)
        # are attached to their parent's group as a `preorder` section.
        # Pass 3: totals are re-summed across sections so groups with a
        # split (primary + preorder) get the combined figures.
        "DO $$ "
        "DECLARE r RECORD; new_gid UUID; "
        "BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM orders WHERE group_id IS NULL) THEN RETURN; END IF; "
        "FOR r IN SELECT * FROM orders "
        "         WHERE parent_order_id IS NULL AND group_id IS NULL "
        "         ORDER BY created_at LOOP "
        "  new_gid := gen_random_uuid(); "
        "  INSERT INTO order_groups ("
        "    id, page_id, order_code, psid, customer_name, customer_phone, "
        "    district, upazila, union_area, post_code, street_address, landmark, "
        "    subtotal, delivery_zone, delivery_charge, total_price, "
        "    transaction_id, payment_phone, payment_method, "
        "    cleanup_at, created_at, updated_at"
        "  ) VALUES ("
        "    new_gid, r.page_id, r.order_code, r.psid, r.customer_name, r.customer_phone, "
        "    r.district, r.upazila, r.union_area, r.post_code, r.street_address, r.landmark, "
        "    r.total_price - COALESCE(r.delivery_charge, 0), "
        "    r.delivery_zone, r.delivery_charge, r.total_price, "
        "    r.transaction_id, r.payment_phone, r.payment_method, "
        "    r.cleanup_at, r.created_at, r.updated_at"
        "  ); "
        "  UPDATE orders SET group_id = new_gid, "
        "         section = CASE WHEN status::text = 'preorder' "
        "                        THEN 'preorder'::order_section_enum "
        "                        ELSE 'normal'::order_section_enum END "
        "  WHERE id = r.id; "
        "END LOOP; "
        "FOR r IN SELECT o.id AS oid, p.group_id AS pgid "
        "         FROM orders o JOIN orders p ON p.id = o.parent_order_id "
        "         WHERE o.parent_order_id IS NOT NULL AND o.group_id IS NULL LOOP "
        "  UPDATE orders SET group_id = r.pgid, "
        "         section = 'preorder'::order_section_enum "
        "  WHERE id = r.oid; "
        "END LOOP; "
        "UPDATE order_groups g SET "
        "  subtotal = COALESCE((SELECT SUM(o.total_price - COALESCE(o.delivery_charge, 0)) "
        "                       FROM orders o WHERE o.group_id = g.id), g.subtotal), "
        "  total_price = COALESCE((SELECT SUM(o.total_price) "
        "                          FROM orders o WHERE o.group_id = g.id), g.total_price); "
        "END $$",
    ]
    # Each statement runs in its own transaction. `ALTER TYPE ... ADD VALUE`
    # commits before the newly-added enum value becomes usable in subsequent
    # statements, so a shared transaction would break the preorder backfill.
    for stmt in statements:
        try:
            with engine.begin() as conn:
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
