"""Backend startup orchestrator.

Runs once per process start (from app.main) and is fully idempotent.
Every step is designed so the same code path serves both a fresh container
start (docker compose down -v + up) and a normal restart.

Each concern lives in its own module in this package; this file only wires
them together. To add a new startup step, drop a new module in here and call
it from `run_startup`.

Public API (called from app.main):
    - enable_extensions(engine)     — before Base.metadata.create_all()
    - run_startup(engine, session)  — after Base.metadata.create_all()
"""
from __future__ import annotations

from sqlalchemy.engine import Engine

from app.bootstrap.postgres import enable_extensions, create_indexes
from app.bootstrap.admin import sync_admin_from_env
from app.bootstrap.legacy_skus import seed_legacy_skus
from app.bootstrap.subscription import seed_subscription

__all__ = ["enable_extensions", "run_startup"]


def run_startup(engine: Engine, session_factory) -> None:
    """Called once from app.main after Base.metadata.create_all().

    Order matters:
      1. Indexes             — tables must already exist (create_all ran before this).
      2. Admin sync          — reads .env, overwrites the single admin row every boot.
      3. Legacy SKU seed     — 3-SKU model (S5.M1). Delete-target for S6.C1.
      4. Subscription seed   — BundlePack + GlobalConfig from backend/config/*.json.
    """
    create_indexes(engine)
    db = session_factory()
    try:
        sync_admin_from_env(db)
        seed_legacy_skus(db)
        seed_subscription(db)
    finally:
        db.close()
