"""BundlePack + GlobalConfig seed (S6.M6, Appendix F).

Source of truth is backend/config/subscription_packages.json so package
pricing / quotas / Bangla message templates can be edited without a code
deploy. Seed is idempotent — admin edits made via /admin/packages after boot
are preserved on restart. To force a re-seed of the latest JSON values, DB-
reset (docker compose down -v && up -d).
"""
from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy.orm import Session

from app import models


# backend/app/bootstrap/subscription.py → backend/config/subscription_packages.json
_CONFIG_PATH: Path = (
    Path(__file__).resolve().parent.parent.parent / "config" / "subscription_packages.json"
)


def _load_config() -> dict:
    """Read the packages + global_config JSON. Missing file is a hard error
    (misconfigured deploy); missing top-level keys are tolerated as empty
    lists so a partially-edited file doesn't crash startup."""
    if not _CONFIG_PATH.exists():
        raise FileNotFoundError(
            f"[bootstrap.subscription] Config not found at {_CONFIG_PATH}. "
            f"Restore backend/config/subscription_packages.json (see plan Appendix F)."
        )
    with _CONFIG_PATH.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return {
        "packages": data.get("packages", []),
        "global_config": data.get("global_config", []),
    }


def seed_subscription(db: Session) -> None:
    """Insert BundlePack + GlobalConfig rows whose code / key isn't yet
    present. Never updates or deletes existing rows."""
    cfg = _load_config()
    added = 0
    for row in cfg["packages"]:
        if not db.query(models.BundlePack).filter_by(code=row["code"]).first():
            db.add(models.BundlePack(**row))
            added += 1
    for row in cfg["global_config"]:
        if not db.query(models.GlobalConfig).filter_by(key=row["key"]).first():
            db.add(models.GlobalConfig(**row))
            added += 1
    if added:
        db.commit()
        print(f"[bootstrap.subscription] added {added} row(s) from {_CONFIG_PATH.name}.")
    else:
        print("[bootstrap.subscription] nothing to add — all rows already present.")
