"""Service for reading and deleting per-page conversation logs.

Layout (Log Portal, N50): logs/pages/{page}/{psid}/{YYYY-MM-DD}.jsonl — one
JSON object per line, one file per local day. Only today + yesterday exist;
the log maintenance job deletes older days. Readers merge the day files in
date order, so the admin viewer still shows one continuous conversation.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from app.modules.bot.services.conversation_logger import _LOGS_ROOT, _sanitize
from app.shared.conversation_code import conversation_code


def _page_log_dir(page_username: str) -> Path:
    return _LOGS_ROOT / _sanitize(page_username, "unknown_page")


def _day_files(psid_dir: Path) -> list[Path]:
    return sorted(psid_dir.glob("*.jsonl"), key=lambda p: p.name)


def _read_jsonl(path: Path) -> list[dict]:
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


def _read_entries(psid_dir: Path) -> list[dict]:
    entries: list[dict] = []
    for path in _day_files(psid_dir):
        entries.extend(_read_jsonl(path))
    return entries


def psid_folders(page_username: str) -> list[str]:
    """Customers (folder names) that have at least one day file for this page."""
    page_dir = _page_log_dir(page_username)
    if not page_dir.exists():
        return []
    return [d.name for d in sorted(page_dir.iterdir()) if d.is_dir() and _day_files(d)]


def list_psids(page_username: str, page_id=None) -> list[dict]:
    """One row per customer. With `page_id` each row also carries its
    conversation `code` (N52) for sharing with a System Monitor token."""
    page_dir = _page_log_dir(page_username)
    if not page_dir.exists():
        return []
    results = []
    for psid_dir in sorted(page_dir.iterdir()):
        if not psid_dir.is_dir() or not _day_files(psid_dir):
            continue
        entries = _read_entries(psid_dir)
        in_count = sum(1 for e in entries if e.get("dir") == "in")
        out_count = sum(1 for e in entries if e.get("dir") == "out")
        last_ts = entries[-1].get("ts") if entries else None
        results.append({
            "psid": psid_dir.name,
            "code": conversation_code(page_id, psid_dir.name) if page_id is not None else None,
            "message_count": in_count,
            "reply_count": out_count,
            "last_activity": last_ts,
        })
    return results


def get_entries(page_username: str, psid: str, offset: int = 0, limit: int = 200) -> dict:
    psid_dir = _page_log_dir(page_username) / _sanitize(psid, "unknown_psid")
    if not psid_dir.is_dir():
        return {"psid": psid, "total": 0, "items": []}
    entries = _read_entries(psid_dir)
    return {"psid": psid, "total": len(entries), "items": entries[offset: offset + limit]}


def delete_psid_log(page_username: str, psid: str) -> bool:
    psid_dir = _page_log_dir(page_username) / _sanitize(psid, "unknown_psid")
    if psid_dir.exists():
        shutil.rmtree(psid_dir)
        return True
    return False


def delete_all_logs(page_username: str) -> int:
    page_dir = _page_log_dir(page_username)
    if not page_dir.exists():
        return 0
    count = 0
    for psid_dir in page_dir.iterdir():
        if psid_dir.is_dir():
            shutil.rmtree(psid_dir)
            count += 1
    return count
