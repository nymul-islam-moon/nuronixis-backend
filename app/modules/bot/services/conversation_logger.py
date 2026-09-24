"""Per-page structured conversation log (JSONL).

When admin flips `page.conversation_log_enabled = true`, every inbound and
outbound message is appended as a JSON line to:

    backend/logs/{page_username}/{psid}/conversations.jsonl

Each outbound entry carries LLM usage + cost pulled from the
llm_cost_tracker contextvar at the moment of writing, so cost is always
per-reply accurate.
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path

from app import models

logger = logging.getLogger(__name__)

_LOGS_ROOT = Path(__file__).resolve().parents[4] / "logs"
_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]+")

USD_TO_BDT_RATE = float(os.getenv("USD_TO_BDT_RATE", "120"))


def _sanitize(segment: str, fallback: str) -> str:
    if not segment:
        return fallback
    cleaned = _UNSAFE_CHARS.sub("_", segment).strip("._-")
    return cleaned or fallback


def _log_path(page: models.Page, psid: str) -> Path:
    page_dir = _sanitize(page.page_username or page.page_name or str(page.id), "unknown_page")
    psid_dir = _sanitize(psid, "unknown_psid")
    return _LOGS_ROOT / page_dir / psid_dir / "conversations.jsonl"


def _append_json(path: Path, entry: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, default=str, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("[CONV LOG] failed to write %s: %s", path, exc)


def log_inbound(page: models.Page | None, psid: str, text: str) -> None:
    if page is None or not psid or not getattr(page, "conversation_log_enabled", False):
        return
    if text is None:
        return
    _append_json(_log_path(page, psid), {
        "ts": datetime.utcnow().isoformat() + "Z",
        "dir": "in",
        "text": text,
    })


def log_outbound(
    page: models.Page | None,
    psid: str,
    text: str,
    *,
    intent: str | None = None,
) -> None:
    if page is None or not psid or not getattr(page, "conversation_log_enabled", False):
        return
    if text is None:
        return
    from app.shared import llm_cost_tracker
    summary = llm_cost_tracker.get_llm_summary()
    cost_usd = summary["cost_usd"]
    cost_bdt = round(cost_usd * USD_TO_BDT_RATE, 4)
    _append_json(_log_path(page, psid), {
        "ts": datetime.utcnow().isoformat() + "Z",
        "dir": "out",
        "text": text,
        "path": summary.get("response_path") or intent,
        "used_llm": summary["used_llm"],
        "cost_usd": cost_usd,
        "cost_bdt": cost_bdt,
    })
