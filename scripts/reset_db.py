#!/usr/bin/env python3
"""
Full database reset for the CueBeeTest backend.

Wipes ALL tables, recreates them from the current models, reseeds the admin +
test customer from .env, and loads the product fixture CSV.

Product rows are inserted raw at this stage (no LLM normalization or
embedding). Sections 2-5 will fill normalization_tier, normalization_status,
identity_text/semantic_text/full_text and the three vector columns via a
reprocess pass once those services exist.

Does NOT touch Docker. After running, you must restart the backend yourself:

    docker compose -f backend/docker-compose.yml restart backend

Usage from backend/:
    python scripts/reset_db.py                      # full reset + seed
    python scripts/reset_db.py --skip-products      # reset schema + admin only
    python scripts/reset_db.py --dry-run            # show plan, do nothing
"""

import argparse
import csv
import json
import os
import sys
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy import text

# Make `app` importable when running the script directly
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# dotenv is only needed on hosts where env vars aren't already exported.
# Inside the docker container, docker-compose env_file already handles this.
try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv() -> None:
        return None

from app import auth, models  # noqa: E402  ensures all models are registered on Base
from app.database import Base, SessionLocal, engine  # noqa: E402

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "test_products.csv"


def enable_pgvector() -> None:
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector;"))
        # pg_trgm powers Layer 2 (fuzzy) product-name similarity in app/search.py.
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm;"))
    print("[reset_db] extensions: vector + pg_trgm ready")


def drop_and_create() -> None:
    Base.metadata.drop_all(engine)
    print("[reset_db] dropped all tables")
    Base.metadata.create_all(engine)
    print("[reset_db] created all tables from current models")


def create_hnsw_indexes() -> None:
    """Create HNSW indexes for the three adaptive vector columns.
    Uses cosine ops to match the text-embedding-3-small L2-normalized output.
    Skipped silently if pgvector < 0.5 or an index already exists."""
    statements = [
        "CREATE INDEX IF NOT EXISTS idx_products_vec_identity "
        "ON products USING hnsw (vec_identity vector_cosine_ops) "
        "WITH (m = 16, ef_construction = 64);",
        "CREATE INDEX IF NOT EXISTS idx_products_vec_semantic "
        "ON products USING hnsw (vec_semantic vector_cosine_ops) "
        "WITH (m = 16, ef_construction = 64);",
        "CREATE INDEX IF NOT EXISTS idx_products_vec_full "
        "ON products USING hnsw (vec_full vector_cosine_ops) "
        "WITH (m = 16, ef_construction = 64);",
        # Trigram index for the pg_trgm-powered fuzzy layer (search.py Layer 2).
        "CREATE INDEX IF NOT EXISTS idx_products_name_trgm "
        "ON products USING gin (lower(product_name) gin_trgm_ops);",
    ]
    with engine.begin() as conn:
        for stmt in statements:
            try:
                conn.execute(text(stmt))
            except Exception as exc:  # noqa: BLE001
                print(f"[reset_db] index creation skipped ({exc.__class__.__name__}): {stmt.split()[5]}")
    print("[reset_db] hnsw + trgm indexes: ready")


def seed_admin(db) -> models.Admin | None:
    email = os.getenv("ADMIN_EMAIL")
    password = os.getenv("ADMIN_PASSWORD")
    name = os.getenv("ADMIN_NAME")
    if not email or not password:
        print("[reset_db] ADMIN_EMAIL / ADMIN_PASSWORD missing — skipping admin seed")
        return None
    admin = models.Admin(email=email, password=auth.hash_password(password), full_name=name)
    db.add(admin)
    db.commit()
    db.refresh(admin)
    print(f"[reset_db] seeded admin: {email}")
    return admin


def seed_test_customer(db) -> models.Customer | None:
    email = os.getenv("CUSTOMER_EMAIL")
    password = os.getenv("CUSTOMER_PASSWORD")
    name = os.getenv("CUSTOMER_NAME") or "Test Customer"
    phone = os.getenv("CUSTOMER_PHONE")
    if not email or not password:
        print("[reset_db] CUSTOMER_EMAIL / CUSTOMER_PASSWORD missing — skipping customer seed")
        return None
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
    print(f"[reset_db] seeded test customer: {email} (id={customer.id})")
    return customer


def _to_decimal(val: str) -> Decimal | None:
    if val is None or val == "":
        return None
    try:
        return Decimal(val)
    except (InvalidOperation, ValueError):
        return None


def _to_int(val: str) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except ValueError:
        return None


def _to_attrs(val: str) -> dict:
    if not val:
        return {}
    try:
        parsed = json.loads(val)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def seed_products(db, customer: models.Customer) -> int:
    """Insert every fixture row as a raw Product (no LLM, no embedding).
    Skips rows with a blank product_name so the CSV's edge case for empties
    doesn't create garbage rows (the real upload flow rejects these at
    validation, and we want the fixture to mirror that outcome)."""
    if not FIXTURE_PATH.exists():
        print(f"[reset_db] fixture not found at {FIXTURE_PATH} — skipping product seed")
        return 0

    inserted = 0
    skipped = 0
    with FIXTURE_PATH.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            name = (row.get("product_name") or "").strip()
            if not name:
                skipped += 1
                continue
            product = models.Product(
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
                # Section 1: leave adaptive-pipeline fields empty. Reprocess in later sections.
                normalization_tier=None,
                normalization_status=None,
                normalization_notes=[],
            )
            db.add(product)
            inserted += 1
    db.commit()
    print(f"[reset_db] seeded {inserted} products from fixture ({skipped} rows skipped: blank name)")
    return inserted


def main() -> None:
    parser = argparse.ArgumentParser(description="Full DB reset for CueBeeTest backend")
    parser.add_argument("--skip-products", action="store_true", help="Reset schema + admin only")
    parser.add_argument("--dry-run", action="store_true", help="Print plan without touching the DB")
    args = parser.parse_args()

    load_dotenv()

    if args.dry_run:
        print("[reset_db] DRY RUN — no changes will be made")
        print("  1. CREATE EXTENSION IF NOT EXISTS vector")
        print("  2. Base.metadata.drop_all(engine)")
        print("  3. Base.metadata.create_all(engine)")
        print("  4. Seed admin from ADMIN_EMAIL / ADMIN_PASSWORD")
        print("  5. Seed test customer from CUSTOMER_EMAIL / CUSTOMER_PASSWORD")
        if not args.skip_products:
            print(f"  6. Load products from {FIXTURE_PATH}")
        return

    enable_pgvector()
    drop_and_create()
    create_hnsw_indexes()

    db = SessionLocal()
    try:
        seed_admin(db)
        customer = seed_test_customer(db)
        if not args.skip_products and customer is not None:
            seed_products(db, customer)
    finally:
        db.close()

    print()
    print("[reset_db] DONE.")
    print("[reset_db] Restart the backend now so create_all runs cleanly on your side too:")
    print("  docker compose -f backend/docker-compose.yml restart backend")


if __name__ == "__main__":
    main()
