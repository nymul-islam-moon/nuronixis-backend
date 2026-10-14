"""Read the conversations a grant allows, masked (N64).

Replaces the N52 whole-thread codes: a messages token can only open the
conversations named by its grant. Customer ids (PSIDs) never leave the server;
Claude only ever sees the Meta message id of each conversation. Phone numbers,
payment / transaction ids and emails are masked.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app import models
from app.core import log_portal
from app.modules.bot.services import conversation_log_service
from app.modules.ops.services import grant_service, log_reader
from app.modules.pages.services import page_service
from app.shared.pii_mask import mask_text

_ENTRY_FIELDS = ("ts", "dir", "path", "used_llm", "cost_usd", "cost_bdt", "trace")


class ConversationGone(Exception):
    """In the grant, but no longer in the message log (kept: today + yesterday)."""


def _page(db: Session, item: dict):
    page_id = grant_service.to_uuid(item.get("page_id"))
    return page_service.get_page(db, page_id) if page_id else None


def list_for_grant(db: Session, grant: models.OpsConversationGrant) -> list[dict]:
    out = []
    for item in grant.conversations or []:
        page = _page(db, item)
        entries = (conversation_log_service.get_conversation(grant_service.page_key(page), item["psid"], item["mid"])
                   if page else [])
        out.append({
            "mid": item["mid"],
            "page_name": page.page_name if page else None,
            "time": entries[0].get("ts") if entries else None,
            "messages": sum(1 for e in entries if e.get("dir") == "in"),
            "replies": sum(1 for e in entries if e.get("dir") == "out"),
            "available": bool(entries),
        })
    return out


def read(db: Session, grant: models.OpsConversationGrant, mid: str, include_logs: bool = False) -> dict | None:
    """The conversation, masked. None when `mid` is not in the grant; raises
    ConversationGone when it is but the log no longer holds it."""
    item = grant_service.find_conversation(grant, mid)
    if item is None:
        return None
    page = _page(db, item)
    entries = (conversation_log_service.get_conversation(grant_service.page_key(page), item["psid"], mid)
               if page else [])
    if not entries:
        raise ConversationGone(mid)
    items = []
    for entry in entries:
        row = {k: entry.get(k) for k in _ENTRY_FIELDS if k in entry}
        row["text"] = mask_text(entry.get("text"))
        items.append(row)
    result = {
        "mid": mid,
        "page_name": page.page_name,
        "page_username": page.page_username,
        "masked": True,
        "items": items,
    }
    if include_logs:
        trace = next((e.get("trace") for e in entries if e.get("trace")), None)
        result["trace"] = trace
        result["logs"] = (log_reader.read_logs(sources=list(log_portal.SOURCES), level=None, q=None, rid=trace,
                                               since_minutes=24 * 60, limit=200) if trace else [])
    return result
