"""Log retention + dynamic log budget (N50). Runs every 10 minutes in the
worker (ARQ cron) and right after an admin presses "Clean up".

Rules, in order:
  1. System logs keep a rolling 12-hour window (hour files older are deleted).
  2. Budget = log_budget_percent of total disk (min 200 MB). Over it → the
     oldest system hours go first (the current hour is never cut here).
  3. Free-disk guard: below 15 % free, shrink further — system hours down to
     the last 2.
Grouped errors (7 days) and the token audit trail (30 days) are pruned too.
"""
from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from app.core import log_portal
from app.integrations import scheduler_state
from app.modules.ops.repositories import ops_repo

SYSTEM_WINDOW_HOURS = 12
DEFAULT_BUDGET_PERCENT = 5.0
MIN_BUDGET_BYTES = 200 * 1024 * 1024
FREE_DISK_GUARD_PCT = 15.0
_NGINX_ERROR_LOG_MAX = 20 * 1024 * 1024
BUDGET_KEY = "log_budget_percent"
STATUS_FILE = "maintenance.json"


# ── Sizes ──────────────────────────────────────────────────────────────────

def dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def disk_usage() -> dict:
    du = shutil.disk_usage(log_portal.LOGS_ROOT if log_portal.LOGS_ROOT.exists() else "/")
    return {"total": du.total, "used": du.used, "free": du.free,
            "free_pct": round(du.free * 100 / du.total, 2) if du.total else 0.0}


_BUDGET_CACHE_SECONDS = 6 * 3600


def guard_reason(check_folder: bool = True) -> str | None:
    """Why the log files need cleaning right now, or None. No database: the free-disk percentage is one system
    call, and the budget setting comes from its Redis cache (the default when it is not cached yet)."""
    if disk_usage()["free_pct"] < FREE_DISK_GUARD_PCT:
        return "free disk below the guard"
    if check_folder:
        cached = scheduler_state.cache_get(BUDGET_KEY)
        try:
            pct = float(cached) if cached is not None else DEFAULT_BUDGET_PERCENT
        except ValueError:
            pct = DEFAULT_BUDGET_PERCENT
        limit = max(MIN_BUDGET_BYTES, int(disk_usage()["total"] * pct / 100))
        if dir_size(log_portal.SYSTEM_DIR) > limit:
            return "system logs over their budget"
    return None


def budget_percent(db: Session) -> float:
    """The log budget setting. Cached in Redis, so the hourly log cleanup does not read the database."""
    cached = scheduler_state.cache_get(BUDGET_KEY)
    if cached is not None:
        try:
            return float(cached)
        except ValueError:
            pass
    raw = ops_repo.get_config(db, BUDGET_KEY)
    try:
        pct = float(raw) if raw is not None else DEFAULT_BUDGET_PERCENT
    except ValueError:
        pct = DEFAULT_BUDGET_PERCENT
    scheduler_state.cache_set(BUDGET_KEY, str(pct), _BUDGET_CACHE_SECONDS)
    return pct


def set_budget_percent(db: Session, pct: float) -> None:
    ops_repo.set_config(db, BUDGET_KEY, str(pct), "Log Portal budget as % of total disk (N50).")
    scheduler_state.cache_drop(BUDGET_KEY)


def budget(db: Session) -> dict:
    pct = budget_percent(db)
    disk = disk_usage()
    total = max(MIN_BUDGET_BYTES, int(disk["total"] * pct / 100))
    system_used = dir_size(log_portal.SYSTEM_DIR)
    return {
        "percent": pct,
        "total_bytes": total,
        "system_limit_bytes": total,
        "system_used_bytes": system_used,
        "used_bytes": system_used,
        "system_window_hours": SYSTEM_WINDOW_HOURS,
        "min_bytes": MIN_BUDGET_BYTES,
        "free_disk_guard_pct": FREE_DISK_GUARD_PCT,
    }


# ── File inventories ───────────────────────────────────────────────────────

def _system_files() -> list[tuple[datetime, Path]]:
    """All hour files of every source, oldest first."""
    out = []
    for source in log_portal.SOURCES:
        d = log_portal.SYSTEM_DIR / source
        if not d.is_dir():
            continue
        for p in d.glob("*.jsonl"):
            try:
                hour = datetime.strptime(p.stem, "%Y%m%d-%H").replace(tzinfo=timezone.utc)
            except ValueError:
                hour = datetime.fromtimestamp(0, timezone.utc)   # unknown name: oldest
            out.append((hour, p))
    out.sort(key=lambda pair: pair[0])
    return out


def erase_legacy_page_logs() -> int:
    """Delete every per-page conversation file left by the removed Conversation
    Logs feature, so no old customer message stays on the server. Returns the
    number of files removed."""
    root = log_portal.PAGES_DIR
    if not root.is_dir():
        return 0
    count = sum(1 for p in root.rglob("*") if p.is_file())
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    return count


def _remove(path: Path) -> int:
    try:
        size = path.stat().st_size
        path.unlink()
        return size
    except OSError:
        return 0


# ── The job ────────────────────────────────────────────────────────────────

def run(db: Session) -> dict:
    """Both parts at once (the System Monitor's Clean up now)."""
    summary = {**run_files(db), **prune_tables(db)}
    db.commit()                                     # prune_tables leaves the commit to its caller
    _write_status(summary)
    return summary


def run_files(db: Session) -> dict:
    """The log files: the rolling window, the budget and the free-disk guard. No database work (the budget
    setting is cached)."""
    log_portal.ensure_dirs()
    now = datetime.now(timezone.utc)
    freed_system = 0
    warnings: list[str] = []

    # 1. rolling system window
    cutoff = now - timedelta(hours=SYSTEM_WINDOW_HOURS)
    current_hour = now.replace(minute=0, second=0, microsecond=0)
    for hour, path in _system_files():
        if hour < cutoff.replace(minute=0, second=0, microsecond=0):
            freed_system += _remove(path)
    nginx_err = log_portal.SYSTEM_DIR / "nginx" / "error.log"
    try:
        if nginx_err.stat().st_size > _NGINX_ERROR_LOG_MAX:
            freed_system += nginx_err.stat().st_size
            os.truncate(nginx_err, 0)
    except OSError:
        pass

    # 2. budget
    b = budget(db)
    if b["system_used_bytes"] > b["system_limit_bytes"]:
        over = b["system_used_bytes"] - b["system_limit_bytes"]
        for hour, path in _system_files():
            if over <= 0 or hour >= current_hour:
                break
            got = _remove(path)
            over -= got
            freed_system += got

    # 3. free-disk guard
    if disk_usage()["free_pct"] < FREE_DISK_GUARD_PCT:
        warnings.append(f"Free disk below {FREE_DISK_GUARD_PCT:.0f}% — logs were shrunk to protect the server.")
        keep_from = current_hour - timedelta(hours=1)
        for hour, path in _system_files():
            if hour < keep_from:
                freed_system += _remove(path)

    summary = {
        "ran_at": now.isoformat(),
        "freed_bytes": freed_system,
        "freed_system_bytes": freed_system,
        "warnings": warnings,
    }
    _write_status({**(last_status() or {}), **summary})
    return summary


def prune_tables(db: Session) -> dict:
    """Retention of the small tables: grouped errors after 7 days, the token audit log after 30 days.
    Caller commits."""
    from app.modules.ops.services import error_tracker, token_service
    return {"errors_pruned": error_tracker.prune(db), "access_logs_pruned": token_service.prune_access_logs(db)}


def _write_status(summary: dict) -> None:
    path = log_portal.OPS_DIR / STATUS_FILE
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(summary))
        os.replace(tmp, path)
    except OSError:
        pass


def last_status() -> dict | None:
    try:
        return json.loads((log_portal.OPS_DIR / STATUS_FILE).read_text())
    except (OSError, ValueError):
        return None
