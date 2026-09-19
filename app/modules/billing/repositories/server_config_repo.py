"""Server config accessor — the single server record admins size subscriptions
against (Phase 1 of the subscription/server-capacity redesign).

Stored as GlobalConfig rows (same singleton key/value store used for the
grace-period/Bangla-template config) rather than a dedicated table — there is
exactly one server record system-wide (single-server design, per spec).

Keys used:
  server_name          — free text label
  server_size_gb        — disk size in GB (drives storage-capacity math)
  server_price_bdt      — price for one billing period
  server_duration_days  — days that price_bdt covers (e.g. 30 for monthly)
"""
from typing import Optional

from sqlalchemy.orm import Session

from app.modules.billing.repositories import global_config_repo

_KEYS = (
    "server_name",
    "server_size_gb",
    "server_price_bdt",
    "server_duration_days",
)


def get_raw(db: Session) -> dict:
    """Returns the raw string values for every server key, None if unset."""
    return {key: global_config_repo.get_value(db, key) for key in _KEYS}


def is_configured(db: Session) -> bool:
    raw = get_raw(db)
    return all(raw[key] is not None for key in _KEYS)


def set_server(
    db: Session,
    *,
    server_name: str,
    server_size_gb: float,
    server_price_bdt: int,
    server_duration_days: int,
) -> None:
    global_config_repo.set_value(db, "server_name", server_name,
                                  description="Server settings — Phase 1 (subscription/server capacity)")
    global_config_repo.set_value(db, "server_size_gb", str(server_size_gb))
    global_config_repo.set_value(db, "server_price_bdt", str(server_price_bdt))
    global_config_repo.set_value(db, "server_duration_days", str(server_duration_days))
