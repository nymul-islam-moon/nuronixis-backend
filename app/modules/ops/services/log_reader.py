"""Read the system logs of the Log Portal (N50).

Files are read from the end in small chunks, newest line first, and reading
stops as soon as enough lines matched or the time window is passed — so a
search never loads a whole file into memory (the server has 4 GB RAM and no
swap).
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from app.core import log_portal

MAX_LIMIT = 1000
_CHUNK = 64 * 1024
_LEVEL_RANK = {"debug": 0, "info": 1, "warning": 2, "warn": 2, "error": 3, "critical": 4, "crit": 4,
               "alert": 4, "emerg": 4, "notice": 1}
_NGINX_ERR = re.compile(r"^(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}) \[(\w+)\] (.*)$")


def hour_files(source: str) -> list[Path]:
    """Hour files of one source, newest first."""
    d = log_portal.SYSTEM_DIR / source
    if not d.is_dir():
        return []
    return sorted((p for p in d.glob("*.jsonl")), key=lambda p: p.name, reverse=True)


def reverse_lines(path: Path) -> Iterator[str]:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            rest = b""
            while pos > 0:
                step = min(_CHUNK, pos)
                pos -= step
                fh.seek(pos)
                block = fh.read(step) + rest
                lines = block.split(b"\n")
                rest = lines[0]
                for line in reversed(lines[1:]):
                    if line.strip():
                        yield line.decode("utf-8", "replace")
            if rest.strip():
                yield rest.decode("utf-8", "replace")
    except OSError:
        return


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _normalize(source: str, raw: dict) -> dict:
    entry = dict(raw)
    entry["source"] = source
    # nginx writes request paths as they are; hide conversation codes on read.
    for key in ("path", "msg"):
        if isinstance(entry.get(key), str):
            entry[key] = log_portal.redact(entry[key])
    if "status" in entry and "msg" not in entry:
        # access lines (backend middleware / nginx)
        status = int(entry.get("status") or 0)
        entry.setdefault("level", "error" if status >= 500 else ("warning" if status >= 400 else "info"))
        host = f"{entry['host']} " if entry.get("host") else ""
        entry["msg"] = f"{host}{entry.get('method', '')} {entry.get('path', '')} → {status}"
    entry.setdefault("level", "info")
    return entry


def _nginx_error_lines() -> Iterator[dict]:
    path = log_portal.SYSTEM_DIR / "nginx" / "error.log"
    for line in reverse_lines(path):
        m = _NGINX_ERR.match(line)
        if not m:
            continue
        ts = datetime.strptime(m.group(1), "%Y/%m/%d %H:%M:%S").replace(tzinfo=timezone.utc)
        level = m.group(2)
        yield {"ts": ts.isoformat(), "level": "warning" if level == "warn" else level,
               "msg": log_portal.redact(m.group(3)), "source": "nginx", "type": "error_log"}


def _source_entries(source: str) -> Iterator[dict]:
    for path in hour_files(source):
        for line in reverse_lines(path):
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(raw, dict):
                yield _normalize(source, raw)


def _matches(entry: dict, min_rank: int, q: str | None, rid: str | None) -> bool:
    if _LEVEL_RANK.get(str(entry.get("level", "info")).lower(), 1) < min_rank:
        return False
    if rid and rid not in str(entry.get("rid", "")):
        return False
    if q:
        hay = json.dumps(entry, ensure_ascii=False).lower()
        if q.lower() not in hay:
            return False
    return True


def read_logs(*, sources: list[str], level: str | None = None, q: str | None = None,
              rid: str | None = None, since_minutes: int = 60, limit: int = 200) -> list[dict]:
    limit = max(1, min(limit, MAX_LIMIT))
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=max(1, since_minutes))
    min_rank = _LEVEL_RANK.get((level or "info").lower(), 1)

    collected: list[tuple[datetime, dict]] = []
    streams = [(s, _source_entries(s)) for s in sources if s in log_portal.SOURCES]
    if "nginx" in sources:
        streams.append(("nginx", _nginx_error_lines()))
    for _source, stream in streams:
        found = 0
        for entry in stream:
            ts = _parse_ts(entry.get("ts"))
            if ts is None:
                continue
            if ts < cutoff:
                break
            if _matches(entry, min_rank, q, rid):
                collected.append((ts, entry))
                found += 1
                if found >= limit:
                    break
    collected.sort(key=lambda pair: pair[0], reverse=True)
    return [e for _, e in collected[:limit]]


def access_stats(minutes: int) -> dict:
    """Request count and 5xx count of the API over the last `minutes`."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    total = errors = 0
    for entry in _source_entries("backend"):
        ts = _parse_ts(entry.get("ts"))
        if ts is None:
            continue
        if ts < cutoff:
            break
        if entry.get("type") != "access":
            continue
        total += 1
        if int(entry.get("status") or 0) >= 500:
            errors += 1
    return {"requests": total, "errors_5xx": errors,
            "error_rate_pct": round(errors * 100 / total, 2) if total else 0.0}
