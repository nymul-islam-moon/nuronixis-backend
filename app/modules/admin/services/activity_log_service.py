"""Admin activity log — reads `logs/system.log` (JSONL) and serves filtered
slices to the admin UI (S2.M4).

Lives in modules/admin/services/ because only admins ever query it; the log
file itself is owned by shared/system_log.py.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Optional

# Same location shared/system_log.py writes to.
_LOG_PATH = Path(__file__).resolve().parents[4] / "logs" / "system.log"

# Common event kinds surfaced by system_log across the codebase.
# The UI shows these as dropdown options; anything not listed still filters
# freely via the free-text `kind` param.
KNOWN_KINDS: list[str] = [
    "admin_login",
    "page_login",
    "page_register",
    "page_meta_connect",
    "business_info_updated",
    "upload",
    "page_password_reset_requested",
    "page_password_reset_confirmed",
    "token_refresh",
]

MAX_SCAN_LINES = 50_000  # hard cap so a runaway log can't OOM the process


def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        # Accept "YYYY-MM-DD" or full ISO.
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _row_matches(
    row: dict,
    kind: Optional[str],
    actor: Optional[str],
    result: Optional[str],
    start: Optional[datetime],
    end: Optional[datetime],
) -> bool:
    if kind and row.get("kind") != kind:
        return False
    if result and str(row.get("result", "")).lower() != result.lower():
        return False
    if actor:
        needle = actor.lower()
        # Match any of the identity-ish fields we know system_log emits.
        hay = " ".join(
            str(row.get(f, "")) for f in ("email", "page_username", "page_id", "identity")
        ).lower()
        if needle not in hay:
            return False
    ts = _parse_dt(row.get("ts"))
    if start and ts and ts < start:
        return False
    if end and ts and ts > end:
        return False
    return True


def list_activity(
    kind: Optional[str] = None,
    actor: Optional[str] = None,
    result: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    offset: int = 0,
    limit: int = 50,
) -> dict:
    """Return the newest matching rows first. Reads the tail of the JSONL
    file (bounded by MAX_SCAN_LINES) so a large log doesn't crush latency.
    Total count reflects matches within the scanned window, not the whole
    file — same trade-off every log-viewer makes."""
    limit = max(1, min(500, limit))
    offset = max(0, offset)
    start = _parse_dt(start_date)
    end = _parse_dt(end_date)

    if not _LOG_PATH.exists():
        return {"items": [], "total": 0, "offset": offset, "limit": limit,
                "scanned_from_end": True, "known_kinds": KNOWN_KINDS}

    # Read up to the last MAX_SCAN_LINES lines. For dev volume this is fine;
    # if the log grows past this in prod, an ARQ job should archive it.
    with _LOG_PATH.open("r", encoding="utf-8", errors="replace") as f:
        tail = f.readlines()[-MAX_SCAN_LINES:]

    parsed: list[dict] = []
    for raw in tail:
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if _row_matches(row, kind, actor, result, start, end):
            parsed.append(row)

    # Newest-first
    parsed.reverse()
    total = len(parsed)
    page = parsed[offset : offset + limit]

    return {
        "items": page,
        "total": total,
        "offset": offset,
        "limit": limit,
        "scanned_from_end": len(tail) == MAX_SCAN_LINES,
        "known_kinds": KNOWN_KINDS,
    }
