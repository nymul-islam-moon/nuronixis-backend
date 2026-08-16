"""Backend startup bootstrap.

Runs once per process start (from app.main) and is fully idempotent:

- Enables Postgres extensions (pgvector, pg_trgm)
- Creates HNSW + trigram + GIN indexes with IF NOT EXISTS
- Syncs the admin row from ADMIN_EMAIL / ADMIN_PASSWORD in .env every time

That's it — the admins table is the ONLY table seeded on boot. No test
customer, no fixture products, no other data. Everything else (customers,
pages, products) is created through the normal API flow.

Because every step is idempotent, the same code path serves both a fresh
container start (docker compose down -v + up) and a normal restart.
"""
from __future__ import annotations

import os

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app import models
from app.core import auth


# ---------------------------------------------------------------------------
# Postgres extensions + indexes
# ---------------------------------------------------------------------------

def enable_extensions(engine: Engine) -> None:
    """Extensions must exist BEFORE Base.metadata.create_all() runs because
    some columns declare vector(...) types that depend on the pgvector type."""
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))


def create_indexes(engine: Engine) -> None:
    """All indexes SQLAlchemy models don't express natively:
      - HNSW on the three adaptive vector columns (cosine ops)
      - GIN trigram on lower(product_name) for Layer 2 fuzzy match
      - GIN trigram on seed_phrases.phrase for the intent-seed fuzzy layer
      - GIN full-text on semantic_text for Layer 2.5 keyword search

    IF NOT EXISTS makes this safe on every startup."""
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
    ]
    with engine.begin() as conn:
        for stmt in statements:
            try:
                conn.execute(text(stmt))
            except Exception as exc:  # noqa: BLE001
                # HNSW needs pgvector >= 0.5. Log but don't crash startup.
                print(f"[bootstrap] index skipped: {exc}")


# ---------------------------------------------------------------------------
# Admin sync (the ONLY table seeded on boot)
# ---------------------------------------------------------------------------

def sync_admin_from_env(db: Session) -> None:
    """Always-sync (not seed-once): overwrites the single admin row's
    email+password from .env on EVERY startup so editing .env + restarting
    always takes effect — including changing ADMIN_EMAIL itself.
    Single-operator system: lookup by 'first row', not by email match."""
    admin_email = os.getenv("ADMIN_EMAIL")
    admin_password = os.getenv("ADMIN_PASSWORD")
    admin_name = os.getenv("ADMIN_NAME")

    if not admin_email or not admin_password:
        print("[bootstrap] ADMIN_EMAIL/ADMIN_PASSWORD not set — skipping admin sync")
        return

    existing = db.query(models.Admin).first()
    if existing:
        existing.email = admin_email
        existing.password = auth.hash_password(admin_password)
        if admin_name:
            existing.full_name = admin_name
        db.commit()
        print(f"[bootstrap] admin updated from .env — email={admin_email}")
    else:
        db.add(models.Admin(
            email=admin_email,
            password=auth.hash_password(admin_password),
            full_name=admin_name,
        ))
        db.commit()
        print(f"[bootstrap] admin created from .env — email={admin_email}")


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# SKU seed (S5.M1) — 12 reference rows across the three SKU tables. Each
# row is inserted only if its `code` doesn't already exist, so restarts +
# admin edits after boot are never overwritten.
# ---------------------------------------------------------------------------

_SERVER_TIERS: list[dict] = [
    {"code": "tier_basic",   "display_name": "Basic",   "catalog_max": 100,  "price_cents":  99000, "duration_days": 30, "description": "Up to 100 products, 30 days."},
    {"code": "tier_growth",  "display_name": "Growth",  "catalog_max": 500,  "price_cents": 199000, "duration_days": 30, "description": "Up to 500 products, 30 days."},
    {"code": "tier_pro",     "display_name": "Pro",     "catalog_max": 2000, "price_cents": 499000, "duration_days": 30, "description": "Up to 2 000 products, 30 days."},
    {"code": "tier_enterprise", "display_name": "Enterprise", "catalog_max": 10000, "price_cents": 1499000, "duration_days": 30, "description": "Up to 10 000 products, 30 days."},
]

_PRODUCT_PACKS: list[dict] = [
    {"code": "pack_products_50",   "display_name": "50 products",    "product_slots":  50, "price_cents":  25000, "description": "One-time top-up of 50 upload slots."},
    {"code": "pack_products_200",  "display_name": "200 products",   "product_slots": 200, "price_cents":  75000, "description": "One-time top-up of 200 upload slots."},
    {"code": "pack_products_1000", "display_name": "1 000 products", "product_slots":1000, "price_cents": 250000, "description": "One-time top-up of 1 000 upload slots."},
    {"code": "pack_products_5000", "display_name": "5 000 products", "product_slots":5000, "price_cents":1000000, "description": "One-time top-up of 5 000 upload slots."},
]

_MESSAGE_PACKS: list[dict] = [
    {"code": "msg_starter",  "display_name": "Starter — 5 k messages",   "messages":  5000, "price_cents":  15000, "description": "5 000 messenger sends. Stackable."},
    {"code": "msg_growth",   "display_name": "Growth — 20 k messages",   "messages": 20000, "price_cents":  50000, "description": "20 000 messenger sends. Stackable."},
    {"code": "msg_pro",      "display_name": "Pro — 100 k messages",     "messages":100000, "price_cents": 200000, "description": "100 000 messenger sends. Stackable."},
    {"code": "msg_enterprise","display_name": "Enterprise — 500 k messages","messages":500000, "price_cents": 800000, "description": "500 000 messenger sends. Stackable."},
]


def _seed_sku_rows(db: Session) -> None:
    """Seed-once idempotent: insert reference SKU rows whose `code` is not
    yet present. Never updates or deletes existing rows."""
    total_added = 0
    for row in _SERVER_TIERS:
        if not db.query(models.ServerAccessTier).filter_by(code=row["code"]).first():
            db.add(models.ServerAccessTier(**row))
            total_added += 1
    for row in _PRODUCT_PACKS:
        if not db.query(models.ProductPack).filter_by(code=row["code"]).first():
            db.add(models.ProductPack(**row))
            total_added += 1
    for row in _MESSAGE_PACKS:
        if not db.query(models.MessagePack).filter_by(code=row["code"]).first():
            db.add(models.MessagePack(**row))
            total_added += 1
    if total_added:
        db.commit()
        print(f"[bootstrap] SKU seed — added {total_added} row(s).")
    else:
        print("[bootstrap] SKU seed — nothing to do (all 12 rows already present).")


def run_startup(engine: Engine, session_factory) -> None:
    """Called once from app.main after Base.metadata.create_all().

    Order:
      1. Indexes (tables must already exist).
      2. Admin sync.
      3. Reference SKU seed (S5.M1, idempotent).
    """
    create_indexes(engine)
    db = session_factory()
    try:
        sync_admin_from_env(db)
        _seed_sku_rows(db)
    finally:
        db.close()
