"""Per-page human-readable conversation log.

When admin flips `page.conversation_log_enabled = true`, every inbound and
outbound message is appended to::

    backend/logs/{page_username}/{psid}/conversation.log

Format is intentionally plain text so a human or an LLM can read the file
top-to-bottom and follow the exchange without any parsing. Each entry is a
timestamp + speaker + body, separated by a blank line."""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from pathlib import Path

from app import models

logger = logging.getLogger(__name__)

# Repo layout: backend/app/modules/bot/services/conversation_logger.py
# → …/backend/logs/{page}/{psid}/conversation.log
_LOGS_ROOT = Path(__file__).resolve().parents[4] / "logs"

_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize(segment: str, fallback: str) -> str:
    """Turn a page name / PSID into a filesystem-safe path segment."""
    if not segment:
        return fallback
    cleaned = _UNSAFE_CHARS.sub("_", segment).strip("._-")
    return cleaned or fallback


def _log_path(page: models.Page, psid: str) -> Path:
    page_dir = _sanitize(page.page_username or page.page_name or str(page.id), "unknown_page")
    psid_dir = _sanitize(psid, "unknown_psid")
    return _LOGS_ROOT / page_dir / psid_dir / "conversation.log"


def _append(path: Path, entry: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(entry)
    except OSError as exc:
        logger.warning("[CONV LOG] failed to write %s: %s", path, exc)


def _format(speaker: str, body: str, meta: str | None = None) -> str:
    """One entry = header line + body line(s) + trailing blank line so
    consecutive entries stay visually separated."""
    ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    header = f"[{ts}] {speaker}"
    if meta:
        header += f" ({meta})"
    header += ":"
    stripped = (body or "").rstrip()
    return f"{header}\n{stripped}\n\n"


def log_inbound(page: models.Page | None, psid: str, text: str) -> None:
    """Record a customer message. No-op unless the page has the flag on."""
    if page is None or not psid or not getattr(page, "conversation_log_enabled", False):
        return
    if text is None:
        return
    _append(_log_path(page, psid), _format("CUSTOMER", text))


def log_outbound(
    page: models.Page | None,
    psid: str,
    text: str,
    *,
    intent: str | None = None,
) -> None:
    """Record a bot reply. `intent` (optional) is embedded in the header so
    you can see which branch produced the message when auditing."""
    if page is None or not psid or not getattr(page, "conversation_log_enabled", False):
        return
    if text is None:
        return
    _append(_log_path(page, psid), _format("BOT", text, meta=intent))
