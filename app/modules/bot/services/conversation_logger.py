"""Per-page structured conversation log (JSONL).

When admin flips `page.conversation_log_enabled = true`, every inbound and
outbound message is appended as a JSON line to the Log Portal (N50):

    backend/logs/pages/{page_username}/{psid}/{YYYY-MM-DD}.jsonl

One file per local day; the log maintenance job keeps today + yesterday
(the 12 AM reset). Each entry carries the message's trace id ("trace"), the
same id the worker's system log lines carry.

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
from app.core import log_portal

logger = logging.getLogger(__name__)

_LOGS_ROOT = log_portal.PAGES_DIR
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
    return _LOGS_ROOT / page_dir / psid_dir / f"{log_portal.local_day()}.jsonl"


def _append_json(path: Path, entry: dict) -> None:
    trace = log_portal.request_id_var.get()
    if trace:
        entry["trace"] = trace
    mid = log_portal.message_id_var.get()
    if mid:
        entry["mid"] = mid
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
