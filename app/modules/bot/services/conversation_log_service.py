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


def list_psids(page_username: str) -> list[dict]:
    """One row per customer (a session: the customer's whole thread)."""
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
            "message_count": in_count,
            "reply_count": out_count,
            "last_activity": last_ts,
        })
    return results


def _group_indexes(entries: list[dict]) -> list[list[int]]:
    """Indexes of `entries` grouped into conversations: one customer message plus the
    bot's reply(ies), joined by the Meta message id (`mid`). Entries without a `mid`
    (written before N64, or postbacks) have no Meta id: an inbound one is paired
    with the outbound that directly follows it, anything else stands alone."""
    groups: list[list[int]] = []
    by_mid: dict[str, list[int]] = {}
    open_midless: list[int] | None = None       # an inbound mid-less entry still waiting for its reply
    for i, entry in enumerate(entries):
        mid = entry.get("mid")
        if mid and mid in by_mid:
            by_mid[mid].append(i)
            continue
        if not mid and entry.get("dir") == "out" and open_midless is not None:
            open_midless.append(i)
            open_midless = None
            continue
        group = [i]
        groups.append(group)
        if mid:
            by_mid[mid] = group
            open_midless = None
        else:
            open_midless = group if entry.get("dir") == "in" else None
    return groups


def group_conversations(entries: list[dict]) -> list[dict]:
    """Group a customer's log entries into conversations (see _group_indexes);
    `mid` is None for the ones without a Meta id."""
    return [{"mid": entries[g[0]].get("mid") or None, "ts": entries[g[0]].get("ts"),
             "items": [entries[i] for i in g]} for g in _group_indexes(entries)]


def get_entries(page_username: str, psid: str, offset: int = 0, limit: int = 200) -> dict:
    psid_dir = _page_log_dir(page_username) / _sanitize(psid, "unknown_psid")
    if not psid_dir.is_dir():
        return {"psid": psid, "total": 0, "items": [], "conversations": []}
    entries = _read_entries(psid_dir)
    page = entries[offset: offset + limit]
    return {"psid": psid, "total": len(entries), "items": page, "conversations": group_conversations(page)}


def _rewrite_without(path: Path, drop: set[int]) -> bool:
    """Rewrite one day file without the given line numbers. Returns False when the
    file changed while we worked (the webhook appended) — the caller retries."""
    try:
        before = path.stat().st_size
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    except OSError:
        return True
    kept = [ln for i, ln in enumerate(lines) if i not in drop]
    tmp = path.with_suffix(".tmp")
    if kept:
        tmp.write_text("".join(kept), encoding="utf-8")
    try:
        if path.stat().st_size != before:
            tmp.unlink(missing_ok=True)
            return False
        if kept:
            tmp.replace(path)
        else:
            path.unlink(missing_ok=True)
    except OSError:
        tmp.unlink(missing_ok=True)
    return True


def trim_session(page_username: str, psid: str, mids: list[str] | None = None,
                 keep_last: int | None = None) -> dict:
    """Delete part of one customer's log (a session).

    `mids`: remove those conversations (a conversation = the customer message and
    the bot's reply, joined by Meta's message id). `keep_last`: keep only the newest
    N conversations; entries without a mid count as one conversation each.
    Returns how many conversations / entries were removed and how many remain."""
    psid_dir = _page_log_dir(page_username) / _sanitize(psid, "unknown_psid")
    for _attempt in range(4):
        files = _day_files(psid_dir) if psid_dir.is_dir() else []
        located: list[tuple[Path, int, dict]] = []      # (file, line number, entry), oldest first
        for path in files:
            try:
                raw = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for n, line in enumerate(raw):
                try:
                    located.append((path, n, json.loads(line)))
                except json.JSONDecodeError:
                    continue
        groups = _group_indexes([e for _p, _n, e in located])
        if mids is not None:
            wanted = set(mids)
            doomed = [g for g in groups if located[g[0]][2].get("mid") in wanted]
        else:
            doomed = groups[:max(len(groups) - int(keep_last), 0)]
        drop: dict[Path, set[int]] = {}
        for g in doomed:
            for i in g:
                drop.setdefault(located[i][0], set()).add(located[i][1])
        if all(_rewrite_without(path, lines) for path, lines in drop.items()):
            if psid_dir.is_dir() and not _day_files(psid_dir):
                shutil.rmtree(psid_dir, ignore_errors=True)
            return {"removed_conversations": len(doomed),
                    "removed_entries": sum(len(g) for g in doomed),
                    "remaining_conversations": len(groups) - len(doomed)}
    raise RuntimeError("The log kept changing while it was being trimmed; try again.")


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


def remove_page_log_dir(page_username: str) -> int:
    """Delete a page's whole log folder, the folder itself included (the page is
    gone). Returns how many customer folders it held."""
    page_dir = _page_log_dir(page_username)
    if not page_dir.exists():
        return 0
    count = sum(1 for d in page_dir.iterdir() if d.is_dir())
    shutil.rmtree(page_dir, ignore_errors=True)
    return count
