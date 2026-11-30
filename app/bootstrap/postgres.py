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
import logging

logger = logging.getLogger(__name__)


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
        # N64 — access tokens carry a scope (system | messages) instead of the
        # N52 "can open conversations" flag; conversations are granted with a
        # second token. Old tokens keep working as their closest scope.
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS tester_orders_allowed BOOLEAN NOT NULL DEFAULT false",
        "ALTER TABLE admins ADD COLUMN IF NOT EXISTS role VARCHAR(16) NOT NULL DEFAULT 'super_admin'",
        "ALTER TABLE admins ADD COLUMN IF NOT EXISTS phone VARCHAR(30)",
        "ALTER TABLE admins ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT true",
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS manager_id UUID REFERENCES admins(id) ON DELETE SET NULL",
        "ALTER TABLE admin_notifications ADD COLUMN IF NOT EXISTS recipient_id UUID REFERENCES admins(id) ON DELETE CASCADE",
        "ALTER TABLE admin_notifications ADD COLUMN IF NOT EXISTS recipient_page_id UUID REFERENCES pages(id) ON DELETE CASCADE",
        "ALTER TABLE admin_notifications ADD COLUMN IF NOT EXISTS category VARCHAR(24) NOT NULL DEFAULT 'requests'",
        "ALTER TABLE admin_notifications ADD COLUMN IF NOT EXISTS severity VARCHAR(12) NOT NULL DEFAULT 'info'",
        "ALTER TABLE admin_notifications ADD COLUMN IF NOT EXISTS page_id UUID",
        "ALTER TABLE admin_notifications ADD COLUMN IF NOT EXISTS page_name VARCHAR(120)",
        "ALTER TABLE admin_notifications ADD COLUMN IF NOT EXISTS details JSONB",
        "ALTER TABLE admin_notifications ADD COLUMN IF NOT EXISTS dedupe_key VARCHAR(120)",
        "ALTER TABLE admin_notifications ADD COLUMN IF NOT EXISTS occurrences INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE admin_notifications ADD COLUMN IF NOT EXISTS read_at TIMESTAMP",
        "ALTER TABLE admin_notifications ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMP",
        "ALTER TABLE admin_notifications ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP NOT NULL DEFAULT now()",
        "ALTER TABLE ops_tokens ADD COLUMN IF NOT EXISTS scope TEXT NOT NULL DEFAULT 'system'",
        "ALTER TABLE ops_tokens ADD COLUMN IF NOT EXISTS ttl_hours INTEGER NOT NULL DEFAULT 24",
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='ops_tokens' "
        "AND column_name='can_open_conversations') THEN "
        "UPDATE ops_tokens SET scope='messages' WHERE can_open_conversations; END IF; END $$",
        "ALTER TABLE ops_tokens DROP COLUMN IF EXISTS can_open_conversations",
        "ALTER TABLE ops_tokens DROP COLUMN IF EXISTS can_read_messages",
        # Bot Tester tokens: optional call limit
        "ALTER TABLE ops_tokens ADD COLUMN IF NOT EXISTS max_calls INTEGER",
        "ALTER TABLE ops_tokens ADD COLUMN IF NOT EXISTS page_id UUID REFERENCES pages(id) ON DELETE CASCADE",
        # every Test Lab token is bound to a Page: tokens made before that are removed
        "DELETE FROM ops_tokens WHERE page_id IS NULL",
        "ALTER TABLE ops_tokens ADD COLUMN IF NOT EXISTS calls_used INTEGER NOT NULL DEFAULT 0",
        # Only Bot Tester ("tester") access tokens remain: the system and messages
        # scopes and the conversation grants are gone.
        "DELETE FROM ops_access_logs WHERE token_id IN (SELECT id FROM ops_tokens WHERE scope <> 'tester')",
        "DELETE FROM ops_tokens WHERE scope <> 'tester'",
        "DROP TABLE IF EXISTS ops_conversation_grants",
        "ALTER TABLE ops_access_logs DROP COLUMN IF EXISTS grant_id",
        # Security feature removed: drop its tables and settings
        "DROP TABLE IF EXISTS security_blocked_ips",
        "DROP TABLE IF EXISTS security_allowed_ips",
        "DROP TABLE IF EXISTS security_events",
        "DELETE FROM global_config WHERE key IN ('security_max_failed_logins', 'security_admin_ip_lock')",
        "ALTER TABLE business_profiles DROP COLUMN IF EXISTS restock_eta_days",
        "ALTER TABLE business_profiles DROP COLUMN IF EXISTS return_policy",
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
        # Customer message text now lives only in memory (integrations/chat_memory.py).
        "ALTER TABLE conversation_sessions DROP COLUMN IF EXISTS recent_turns",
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
        "'preorder','confirmed','cancelled'); "
        "ALTER TABLE orders ALTER COLUMN status DROP DEFAULT; "
        "ALTER TABLE orders ALTER COLUMN status TYPE order_status_enum_new "
        "USING status::text::order_status_enum_new; "
        "ALTER TABLE orders ALTER COLUMN status SET DEFAULT 'awaiting_admin_review'; "
        "DROP TYPE order_status_enum; "
        "ALTER TYPE order_status_enum_new RENAME TO order_status_enum; "
        "END IF; "
        "END $$",
        # Who switched the bot off: ["admin", "manager", "page"]. The admin's old sticky off becomes ["admin"].
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS bot_off_by JSONB NOT NULL DEFAULT '[]'::jsonb",
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='pages' "
        "AND column_name='llm_manually_disabled') THEN "
        "UPDATE pages SET bot_off_by = '[\"admin\"]'::jsonb WHERE llm_manually_disabled; "
        "ALTER TABLE pages DROP COLUMN llm_manually_disabled; END IF; END $$",
        "ALTER TABLE pages DROP COLUMN IF EXISTS bot_paused",
        # One shared worker pool (N49) — plans no longer carry a worker weight.
        "ALTER TABLE bundle_packs DROP COLUMN IF EXISTS worker_weight",
        # Home-page visibility is separate from "active" (assignable) — N56.
        "ALTER TABLE bundle_packs ADD COLUMN IF NOT EXISTS show_on_home BOOLEAN NOT NULL DEFAULT true",
        # Self-serve Meta connection (Facebook Login for Business).
        # N61 — page profile photo (copied from Meta on connect).
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS profile_picture TEXT",
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS profile_picture_checked_at TIMESTAMP",
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS meta_connected_via TEXT",
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS meta_connected_by_fb_user_id TEXT",
        "CREATE INDEX IF NOT EXISTS ix_pages_meta_connected_by_fb_user_id "
        "ON pages (meta_connected_by_fb_user_id)",
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS meta_disconnect_reason TEXT",
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS meta_disconnected_at TIMESTAMP",
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS meta_business_id TEXT",
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS meta_business_name TEXT",
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS meta_business_verification_status TEXT",
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS meta_business_primary_page_id TEXT",
        # conversation logs were removed: customer messages are no longer kept anywhere
        "ALTER TABLE pages DROP COLUMN IF EXISTS conversation_log_enabled",
        # customer message and reply text are no longer stored in the webhook audit rows
        "ALTER TABLE tester_runs ADD COLUMN IF NOT EXISTS messages JSONB",
        "ALTER TABLE webhook_events DROP COLUMN IF EXISTS message_text",
        "ALTER TABLE webhook_events DROP COLUMN IF EXISTS response_text",
        # Selling switch (continue / hold) replaces availability_state.
        # Out of stock and discontinued both become "hold" (hidden, kept);
        # stock == 0 + backorder now decides stock-out vs preorder.
        "DO $$ BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname='product_sale_status_enum') THEN "
        "CREATE TYPE product_sale_status_enum AS ENUM ('continue','hold'); "
        "END IF; END $$",
        "ALTER TABLE products "
        "ADD COLUMN IF NOT EXISTS sale_status product_sale_status_enum "
        "NOT NULL DEFAULT 'continue'",
        "CREATE INDEX IF NOT EXISTS ix_products_sale_status ON products (sale_status)",
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_name='products' AND column_name='availability_state') THEN "
        "UPDATE products SET sale_status = 'hold' "
        "WHERE availability_state::text IN ('out_of_stock','discontinued'); "
        "ALTER TABLE products DROP COLUMN availability_state; "
        "END IF; END $$",
        "DROP TYPE IF EXISTS product_availability_state_enum",
        # Every product holds a quantity; legacy blanks (= unlimited) become 0.
        "UPDATE products SET stock = 0 WHERE stock IS NULL",
        "ALTER TABLE products ALTER COLUMN stock SET DEFAULT 0",
        "ALTER TABLE products ALTER COLUMN stock SET NOT NULL",
        # Internal flag never exposed in the UI; stock + backorder replace it.
        "ALTER TABLE business_profiles DROP COLUMN IF EXISTS stock_management_enabled",
        # Variants: a product belongs to a group, and each group has a short code the customer can type.
        "ALTER TABLE products ADD COLUMN IF NOT EXISTS base_name TEXT",
        "ALTER TABLE products ADD COLUMN IF NOT EXISTS group_key TEXT",
        "ALTER TABLE products ADD COLUMN IF NOT EXISTS variant_attrs JSONB NOT NULL DEFAULT '{}'::jsonb",
        "CREATE INDEX IF NOT EXISTS ix_products_group_key ON products (group_key)",
        # Products made before variants are a group of one: named after themselves, as new plain products are.
        "UPDATE products SET base_name = TRIM(product_name), group_key = LOWER(TRIM(product_name)) "
        "WHERE group_key IS NULL AND product_name IS NOT NULL",
        # ...and get a code, numbered from 101 per Page in upload order (codes already given are kept).
        "INSERT INTO product_codes (id, page_id, group_key, code, created_at) "
        "SELECT gen_random_uuid(), g.page_id, g.group_key, "
        "COALESCE((SELECT MAX(pc.code) FROM product_codes pc WHERE pc.page_id = g.page_id), 100) "
        "+ ROW_NUMBER() OVER (PARTITION BY g.page_id ORDER BY g.first_at, g.group_key), now() "
        "FROM (SELECT p.page_id, p.group_key, MIN(p.created_at) AS first_at FROM products p "
        "WHERE p.group_key IS NOT NULL AND NOT EXISTS (SELECT 1 FROM product_codes pc "
        "WHERE pc.page_id = p.page_id AND pc.group_key = p.group_key) "
        "GROUP BY p.page_id, p.group_key) g ON CONFLICT DO NOTHING",
        # Customers waiting for an expert, and customers the bot restricted by itself.
        "ALTER TABLE flagged_customers ADD COLUMN IF NOT EXISTS source VARCHAR(10) NOT NULL DEFAULT 'owner'",
        "ALTER TABLE flagged_customers ADD COLUMN IF NOT EXISTS last_notice_at TIMESTAMP",
        "ALTER TABLE flagged_customers ADD COLUMN IF NOT EXISTS last_message TEXT",
        "ALTER TABLE flagged_customers ADD COLUMN IF NOT EXISTS last_message_at TIMESTAMP",
        # Order records move to Google Sheets: saved customer details and the 24h order TTL are gone,
        # orders can be cancelled, and orders fetched back from a sheet hold no stock until approved.
        "DROP TABLE IF EXISTS customer_checkout_info",
        "ALTER TABLE business_profiles DROP COLUMN IF EXISTS remember_customers",
        "ALTER TABLE order_groups DROP COLUMN IF EXISTS cleanup_at",
        "ALTER TABLE orders DROP COLUMN IF EXISTS cleanup_at",
        "ALTER TABLE order_groups ADD COLUMN IF NOT EXISTS from_sheet_at TIMESTAMP",
        "ALTER TABLE order_groups ADD COLUMN IF NOT EXISTS customer_saved_at TIMESTAMP",
        "ALTER TYPE order_status_enum ADD VALUE IF NOT EXISTS 'cancelled'",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS stock_held BOOLEAN NOT NULL DEFAULT true",
        # "What do you mainly sell?" (optional) on the business setup
        "ALTER TABLE business_profiles ADD COLUMN IF NOT EXISTS main_products VARCHAR(300)",
        # Only "Waiting for you" rows remain: the owner's flags and automatic restrictions are gone
        "DELETE FROM flagged_customers WHERE source IS DISTINCT FROM 'handoff'",
        "UPDATE orders SET stock_held = false WHERE status = 'preorder' AND stock_held",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_google_sheet_links_admin ON google_sheet_links (is_admin) WHERE is_admin",
        # Option codes: product P101's options are P1011, P1012, ... (numbered once, in creation order, never reused)
        "ALTER TABLE products ADD COLUMN IF NOT EXISTS option_no INTEGER",
        "ALTER TABLE product_codes ADD COLUMN IF NOT EXISTS last_option INTEGER NOT NULL DEFAULT 0",
        "UPDATE products p SET option_no = r.n FROM (SELECT x.id, ROW_NUMBER() OVER (PARTITION BY x.page_id, x.group_key "
        "ORDER BY x.created_at, x.id) AS n FROM products x WHERE x.group_key IS NOT NULL AND x.variant_attrs <> '{}'::jsonb "
        "AND NOT EXISTS (SELECT 1 FROM products y WHERE y.page_id = x.page_id AND y.group_key = x.group_key "
        "AND y.option_no IS NOT NULL)) r WHERE p.id = r.id",
        "UPDATE product_codes c SET last_option = m.mx FROM (SELECT page_id, group_key, MAX(option_no) AS mx FROM products "
        "WHERE option_no IS NOT NULL GROUP BY page_id, group_key) m "
        "WHERE c.page_id = m.page_id AND c.group_key = m.group_key AND c.last_option < m.mx",
        # Lifetime totals of confirmed orders (they outlive the orders). Backfilled once from the confirmed orders
        # still in the system; earlier ones that already left cannot be recovered.
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS orders_completed BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE pages ADD COLUMN IF NOT EXISTS sales_completed NUMERIC(14,2) NOT NULL DEFAULT 0",
        "UPDATE pages p SET orders_completed = c.n, sales_completed = c.s FROM (SELECT g.page_id, count(*) AS n, "
        "COALESCE(sum(o.total_price), 0) AS s FROM orders o JOIN order_groups g ON g.id = o.group_id "
        "WHERE o.status = 'confirmed' AND g.psid NOT LIKE 'test-%' GROUP BY g.page_id) c "
        "WHERE c.page_id = p.id AND p.orders_completed = 0",
        "INSERT INTO system_stats (key, value) SELECT 'orders_completed', COALESCE(sum(orders_completed), 0) "
        "FROM pages ON CONFLICT (key) DO NOTHING",
        "INSERT INTO system_stats (key, value) SELECT 'sales_completed', COALESCE(sum(sales_completed), 0) "
        "FROM pages ON CONFLICT (key) DO NOTHING",
    ]
    # Each statement runs in its own transaction. `ALTER TYPE ... ADD VALUE`
    # commits before the newly-added enum value becomes usable in subsequent
    # statements, so a shared transaction would break the preorder backfill.
    for stmt in statements:
        try:
            with engine.begin() as conn:
                conn.execute(text(stmt))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[bootstrap.postgres] column/type skipped: {exc}")


def create_indexes(engine: Engine) -> None:
    """Indexes SQLAlchemy models can't declare natively:
      - HNSW on the three adaptive vector columns (cosine ops)
      - GIN trigram on lower(product_name) for Layer 2 fuzzy match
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
        # Trigram index (product name search).
        "CREATE INDEX IF NOT EXISTS ix_products_name_trgm "
        "ON products USING gin (lower(product_name) gin_trgm_ops)",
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
                logger.warning(f"[bootstrap.postgres] index skipped: {exc}")


def ensure_unique_meta_page_id(engine: Engine) -> None:
    """One Facebook Page can belong to only one `pages` row. Adds a partial
    unique index on meta_page_id — but if duplicates already exist it reports
    them and skips the index instead of failing startup."""
    with engine.begin() as conn:
        dupes = conn.execute(text(
            "SELECT meta_page_id, count(*) FROM pages WHERE meta_page_id IS NOT NULL "
            "GROUP BY meta_page_id HAVING count(*) > 1"
        )).all()
        if dupes:
            listed = ", ".join(f"{d[0]} x{d[1]}" for d in dupes)
            logger.warning(f"[bootstrap.postgres] NOT adding unique index on pages.meta_page_id — duplicates: {listed}")
            return
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_pages_meta_page_id "
            "ON pages (meta_page_id) WHERE meta_page_id IS NOT NULL"
        ))

