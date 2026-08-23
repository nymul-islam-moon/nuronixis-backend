"""Service for reading and deleting per-page conversation logs.

Supports two formats:
  - conversations.jsonl  (new — one JSON object per line)
  - conversation.log     (legacy plain text, auto-parsed into structured entries)
"""
from __future__ import annotations

import json
import re
import shutil
from datetime import datetime
from pathlib import Path

from app.modules.bot.services.conversation_logger import _LOGS_ROOT, _sanitize

_LEGACY_HEADER = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC)\] (CUSTOMER|BOT)(?:\s+\(([^)]*)\))?:\s*$"
)


def _page_log_dir(page_username: str) -> Path:
    return _LOGS_ROOT / _sanitize(page_username, "unknown_page")


def _find_log_file(psid_dir: Path) -> Path | None:
    jsonl = psid_dir / "conversations.jsonl"
    if jsonl.exists():
        return jsonl
    legacy = psid_dir / "conversation.log"
    if legacy.exists():
        return legacy
    return None


def _read_entries(log_file: Path) -> list[dict]:
    if log_file.suffix == ".jsonl":
        return _read_jsonl(log_file)
    return _parse_legacy(log_file)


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


def _parse_legacy(path: Path) -> list[dict]:
    """Parse the old plain-text conversation.log into structured dicts."""
    entries = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return entries

    blocks = re.split(r"\n{2,}", text.strip())
    for block in blocks:
        lines = block.strip().splitlines()
        if not lines:
            continue
        m = _LEGACY_HEADER.match(lines[0])
        if not m:
            continue
        ts_str, speaker, meta = m.group(1), m.group(2), m.group(3)
        body = "\n".join(lines[1:]).strip()
        try:
            ts = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S UTC").isoformat() + "Z"
        except ValueError:
            ts = ts_str
        if speaker == "CUSTOMER":
            entries.append({"ts": ts, "dir": "in", "text": body})
        else:
            entries.append({"ts": ts, "dir": "out", "text": body, "path": meta,
                            "used_llm": None, "cost_usd": None, "cost_bdt": None})
    return entries


def list_psids(page_username: str) -> list[dict]:
    page_dir = _page_log_dir(page_username)
    if not page_dir.exists():
        return []
    results = []
    for psid_dir in sorted(page_dir.iterdir()):
        if not psid_dir.is_dir():
            continue
        log_file = _find_log_file(psid_dir)
        if log_file is None:
            continue
        entries = _read_entries(log_file)
        in_count = sum(1 for e in entries if e.get("dir") == "in")
        out_count = sum(1 for e in entries if e.get("dir") == "out")
        last_ts = entries[-1].get("ts") if entries else None
        results.append({
            "psid": psid_dir.name,
            "message_count": in_count,
            "reply_count": out_count,
            "last_activity": last_ts,
        })
    return results


def get_entries(page_username: str, psid: str, offset: int = 0, limit: int = 200) -> dict:
    psid_safe = _sanitize(psid, "unknown_psid")
    psid_dir = _page_log_dir(page_username) / psid_safe
    log_file = _find_log_file(psid_dir)
    if log_file is None:
        return {"psid": psid, "total": 0, "items": []}
    entries = _read_entries(log_file)
    total = len(entries)
    return {"psid": psid, "total": total, "items": entries[offset: offset + limit]}


def delete_psid_log(page_username: str, psid: str) -> bool:
    psid_safe = _sanitize(psid, "unknown_psid")
    psid_dir = _page_log_dir(page_username) / psid_safe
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
        if psid_dir.is_dir() and _find_log_file(psid_dir) is not None:
            shutil.rmtree(psid_dir)
            count += 1
    return count
