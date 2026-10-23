"""Log retention + dynamic log budget (N50). Runs every 10 minutes in the
worker (ARQ cron) and right after an admin presses "Clean up".

Rules, in order:
  1. System logs keep a rolling 12-hour window (hour files older are deleted).
  2. Page messages keep today + yesterday (local day); older day files are
     deleted — this is the "reset at 12 AM".
  3. Budget = log_budget_percent of total disk (min 200 MB); system logs may
     use 30 % of it, page messages 70 %. Over the share → oldest go first
     (for page messages only yesterday's files; today is never cut here).
  4. Free-disk guard: below 15 % free, shrink further — yesterday's messages,
     then system hours down to the last 2, then today's oldest message files.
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
from app.modules.ops.repositories import ops_repo

SYSTEM_WINDOW_HOURS = 12
DEFAULT_BUDGET_PERCENT = 5.0
MIN_BUDGET_BYTES = 200 * 1024 * 1024
SYSTEM_SHARE = 0.30
PAGES_SHARE = 0.70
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


def budget_percent(db: Session) -> float:
    raw = ops_repo.get_config(db, BUDGET_KEY)
    try:
        return float(raw) if raw is not None else DEFAULT_BUDGET_PERCENT
    except ValueError:
        return DEFAULT_BUDGET_PERCENT


def set_budget_percent(db: Session, pct: float) -> None:
    ops_repo.set_config(db, BUDGET_KEY, str(pct), "Log Portal budget as % of total disk (N50).")


def budget(db: Session) -> dict:
    pct = budget_percent(db)
    disk = disk_usage()
    total = max(MIN_BUDGET_BYTES, int(disk["total"] * pct / 100))
    system_used = dir_size(log_portal.SYSTEM_DIR)
    pages_used = dir_size(log_portal.PAGES_DIR)
    return {
        "percent": pct,
        "total_bytes": total,
        "system_limit_bytes": int(total * SYSTEM_SHARE),
        "pages_limit_bytes": int(total * PAGES_SHARE),
        "system_used_bytes": system_used,
        "pages_used_bytes": pages_used,
        "used_bytes": system_used + pages_used,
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


def _page_files() -> list[tuple[str, float, Path]]:
    """(day, mtime, path) of every page-message file, oldest first."""
    out = []
    if not log_portal.PAGES_DIR.is_dir():
        return out
    for p in log_portal.PAGES_DIR.glob("*/*/*.jsonl"):
        try:
            out.append((p.stem, p.stat().st_mtime, p))
        except OSError:
            pass
    out.sort(key=lambda t: (t[0], t[1]))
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


def _remove_empty_dirs(root: Path) -> None:
    if not root.is_dir():
        return
    for dirpath, _dirs, _files in sorted(os.walk(root), key=lambda t: len(t[0]), reverse=True):
        if Path(dirpath) != root:
            try:
                os.rmdir(dirpath)
            except OSError:
                pass


# ── The job ────────────────────────────────────────────────────────────────

def run(db: Session) -> dict:
    log_portal.ensure_dirs()
    now = datetime.now(timezone.utc)
    freed = {"system": 0, "pages": 0}
    warnings: list[str] = []

    # 1. rolling system window
    cutoff = now - timedelta(hours=SYSTEM_WINDOW_HOURS)
    current_hour = now.replace(minute=0, second=0, microsecond=0)
    for hour, path in _system_files():
        if hour < cutoff.replace(minute=0, second=0, microsecond=0):
            freed["system"] += _remove(path)
    nginx_err = log_portal.SYSTEM_DIR / "nginx" / "error.log"
    try:
        if nginx_err.stat().st_size > _NGINX_ERROR_LOG_MAX:
            freed["system"] += nginx_err.stat().st_size
            os.truncate(nginx_err, 0)
    except OSError:
        pass

    # 2. today + yesterday for page messages
    yesterday = log_portal.local_day(-1)
    today = log_portal.local_day(0)
    for day, _mtime, path in _page_files():
        if day < yesterday:
            freed["pages"] += _remove(path)

    # 3. budget shares
    b = budget(db)
    if b["system_used_bytes"] > b["system_limit_bytes"]:
        over = b["system_used_bytes"] - b["system_limit_bytes"]
        for hour, path in _system_files():
            if over <= 0 or hour >= current_hour:
                break
            got = _remove(path)
            over -= got
            freed["system"] += got
    if b["pages_used_bytes"] > b["pages_limit_bytes"]:
        over = b["pages_used_bytes"] - b["pages_limit_bytes"]
        for day, _mtime, path in _page_files():
            if over <= 0 or day >= today:
                break
            got = _remove(path)
            over -= got
            freed["pages"] += got
        if over > 0:
            warnings.append("Log budget full: today's page messages alone exceed the page-message share. "
                            "Consider raising the log budget %.")

    # 4. free-disk guard
    if disk_usage()["free_pct"] < FREE_DISK_GUARD_PCT:
        warnings.append(f"Free disk below {FREE_DISK_GUARD_PCT:.0f}% — logs were shrunk to protect the server.")
        for day, _mtime, path in _page_files():
            if day < today:
                freed["pages"] += _remove(path)
        keep_from = current_hour - timedelta(hours=1)
        for hour, path in _system_files():
            if hour < keep_from:
                freed["system"] += _remove(path)
        for day, _mtime, path in _page_files():
            if disk_usage()["free_pct"] >= FREE_DISK_GUARD_PCT:
                break
            freed["pages"] += _remove(path)

    _remove_empty_dirs(log_portal.PAGES_DIR)

    # retention of the small tables
    from app.modules.ops.services import error_tracker, token_service
    errors_pruned = error_tracker.prune(db)
    access_pruned = token_service.prune_access_logs(db)

    summary = {
        "ran_at": now.isoformat(),
        "freed_bytes": freed["system"] + freed["pages"],
        "freed_system_bytes": freed["system"],
        "freed_pages_bytes": freed["pages"],
        "errors_pruned": errors_pruned,
        "access_logs_pruned": access_pruned,
        "warnings": warnings,
    }
    _write_status(summary)
    return summary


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
