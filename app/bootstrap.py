"""Backend startup bootstrap.

Runs once per process start (from app.main) and is fully idempotent:

- Enables Postgres extensions (pgvector, pg_trgm)
- Creates HNSW + trigram + GIN indexes with IF NOT EXISTS
- Syncs the admin row from ADMIN_EMAIL / ADMIN_PASSWORD in .env every time
- Creates the test customer from CUSTOMER_EMAIL if not present
- Loads scripts/fixtures/test_products.csv, but ONLY if that customer was
  just created this startup (never overwrites a live catalog)

Because everything is idempotent, the same code path serves both a fresh
container start (docker compose down -v + up) and a normal restart. There
is no separate reset script to run.
"""
from __future__ import annotations

import csv
import json
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app import auth, models

FIXTURE_PATH = Path(__file__).resolve().parent.parent / "scripts" / "fixtures" / "test_products.csv"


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
# Admin + customer sync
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


def sync_test_customer_from_env(db: Session) -> tuple[models.Customer | None, bool]:
    """Ensure the dev test customer exists (creds from CUSTOMER_* env vars).

    Returns (customer, was_created). was_created=True is used as the gate
    for the fixture seed — we only load fixtures on FIRST creation so live
    catalogs are never overwritten.
    """
    email = os.getenv("CUSTOMER_EMAIL")
    password = os.getenv("CUSTOMER_PASSWORD")
    name = os.getenv("CUSTOMER_NAME") or "Test Customer"
    phone = os.getenv("CUSTOMER_PHONE")

    if not email or not password:
        print("[bootstrap] CUSTOMER_EMAIL/CUSTOMER_PASSWORD not set — skipping test customer sync")
        return None, False

    existing = db.query(models.Customer).filter(models.Customer.email == email).first()
    if existing:
        return existing, False

    customer = models.Customer(
        email=email,
        password=auth.hash_password(password),
        name=name,
        phone=phone,
        is_active=True,
    )
    db.add(customer)
    db.commit()
    db.refresh(customer)
    print(f"[bootstrap] test customer created from .env — email={email} id={customer.id}")
    return customer, True


# ---------------------------------------------------------------------------
# Fixture product seed
# ---------------------------------------------------------------------------

def _to_decimal(val: str | None) -> Decimal | None:
    if val is None or val == "":
        return None
    try:
        return Decimal(val)
    except (InvalidOperation, ValueError):
        return None


def _to_int(val: str | None) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except ValueError:
        return None


def _to_attrs(val: str | None) -> dict:
    if not val:
        return {}
    try:
        parsed = json.loads(val)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def seed_fixture_products(db: Session, customer: models.Customer) -> int:
    """Insert every fixture row as a raw Product for the given customer. Adaptive
    columns (tier/status/vectors) are left NULL — admin can trigger reprocess
    via POST /admin/adaptive/reprocess to fill them in with an LLM run."""
    if not FIXTURE_PATH.exists():
        print(f"[bootstrap] fixture not found at {FIXTURE_PATH} — skipping product seed")
        return 0

    inserted = 0
    skipped_blank = 0
    with FIXTURE_PATH.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            name = (row.get("product_name") or "").strip()
            if not name:
                skipped_blank += 1
                continue
            db.add(models.Product(
                customer_id=customer.id,
                product_name=name,
                category=(row.get("category") or "").strip() or None,
                price=_to_decimal(row.get("price")),
                discount_price=_to_decimal(row.get("discount_price")),
                stock=_to_int(row.get("stock")) or 0,
                description=(row.get("description") or "").strip() or None,
                post_link=(row.get("post_link") or "").strip() or None,
                attributes=_to_attrs(row.get("attributes")),
                is_admin_test=True,
                normalization_tier=None,
                normalization_status=None,
                normalization_notes=[],
            ))
            inserted += 1
    db.commit()
    print(f"[bootstrap] seeded {inserted} fixture products ({skipped_blank} blank rows skipped)")
    return inserted


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def run_startup(engine: Engine, session_factory) -> None:
    """Called once from app.main at import time.

    Order matters:
      1. Extensions BEFORE create_all (vector column types need pgvector).
      2. create_all() creates any missing tables (called by main, not here).
      3. Indexes AFTER tables exist.
      4. Admin sync (always).
      5. Test customer sync (creates if missing).
      6. Fixture products (only on brand-new test customer).
    """
    create_indexes(engine)

    db = session_factory()
    try:
        sync_admin_from_env(db)
        customer, was_created = sync_test_customer_from_env(db)
        if was_created and customer is not None:
            seed_fixture_products(db, customer)
    finally:
        db.close()
