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

from app.bootstrap.postgres import enable_extensions, create_indexes, add_missing_columns, ensure_unique_meta_page_id
from app.bootstrap.admin import sync_admin_from_env
from app.bootstrap.jobs import kill_orphaned_jobs
from app.bootstrap.credentials import encrypt_plaintext_meta_credentials

__all__ = ["enable_extensions", "run_startup"]


def run_startup(engine: Engine, session_factory) -> None:
    """Called once from app.main after Base.metadata.create_all().

    Order matters:
      1. Indexes    — tables must already exist (create_all ran before this).
      2. Admin sync — reads .env, overwrites the single admin row every boot.

    No auto-seeded BundlePacks: plans are created from the admin panel
    (Subscription Packages), where the real cost calculator (server storage
    + message cost) shows the true cost/margin before a price is set —
    seeding fixed guesses on every fresh install was actively misleading
    once that calculator existed. GlobalConfig (grace_period_days, Bangla
    halt/grace templates) also isn't seeded; every read falls back to a
    hardcoded default (see app/core/global_config.py) when no row exists,
    so nothing breaks without it — admin edits those values directly if a
    non-default is ever needed.
    """
    add_missing_columns(engine)
    create_indexes(engine)
    ensure_unique_meta_page_id(engine)
    db = session_factory()
    try:
        sync_admin_from_env(db)
        encrypt_plaintext_meta_credentials(db)
        kill_orphaned_jobs(db)
        from app.modules.site.services import faq_service   # noqa: PLC0415
        faq_service.seed_once(db)                             # the home page's first FAQ, once
        from app.modules.customers.services import order_totals   # noqa: PLC0415
        order_totals.backfill(db)                             # lifetime order totals, first start only
    finally:
        db.close()
