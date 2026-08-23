"""Service for reading and deleting per-page conversation logs.

Logs live at: backend/logs/{page_username}/{psid}/conversations.jsonl
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from app.modules.bot.services.conversation_logger import _LOGS_ROOT, _sanitize

_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def _page_log_dir(page_username: str) -> Path:
    return _LOGS_ROOT / _sanitize(page_username, "unknown_page")


def list_psids(page_username: str) -> list[dict]:
    """List all PSIDs that have a conversation log for the given page."""
    page_dir = _page_log_dir(page_username)
    if not page_dir.exists():
        return []
    results = []
    for psid_dir in sorted(page_dir.iterdir()):
        if not psid_dir.is_dir():
            continue
        log_file = psid_dir / "conversations.jsonl"
        if not log_file.exists():
            continue
        lines = _read_lines(log_file)
        in_count = sum(1 for e in lines if e.get("dir") == "in")
        out_count = sum(1 for e in lines if e.get("dir") == "out")
        last_ts = lines[-1].get("ts") if lines else None
        results.append({
            "psid": psid_dir.name,
            "message_count": in_count,
            "reply_count": out_count,
            "last_activity": last_ts,
        })
    return results


def get_entries(page_username: str, psid: str, offset: int = 0, limit: int = 100) -> dict:
    """Return paginated JSONL entries for a specific PSID."""
    psid_safe = _sanitize(psid, "unknown_psid")
    log_file = _page_log_dir(page_username) / psid_safe / "conversations.jsonl"
    if not log_file.exists():
        return {"psid": psid, "total": 0, "items": []}
    lines = _read_lines(log_file)
    total = len(lines)
    page = lines[offset: offset + limit]
    return {"psid": psid, "total": total, "items": page}


def delete_psid_log(page_username: str, psid: str) -> bool:
    """Delete the log directory for a single PSID. Returns True if deleted."""
    psid_safe = _sanitize(psid, "unknown_psid")
    psid_dir = _page_log_dir(page_username) / psid_safe
    if psid_dir.exists():
        shutil.rmtree(psid_dir)
        return True
    return False


def delete_all_logs(page_username: str) -> int:
    """Delete all PSID log directories for a page. Returns count deleted."""
    page_dir = _page_log_dir(page_username)
    if not page_dir.exists():
        return 0
    count = 0
    for psid_dir in page_dir.iterdir():
        if psid_dir.is_dir() and (psid_dir / "conversations.jsonl").exists():
            shutil.rmtree(psid_dir)
            count += 1
    return count


def _read_lines(path: Path) -> list[dict]:
    entries = []
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
    except OSError:
        pass
    return entries
