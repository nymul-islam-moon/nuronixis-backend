"""Open one conversation by its code, masked (N52).

The code is derived from page + customer (app.shared.conversation_code); this
finds the conversation it belongs to among today's and yesterday's log files,
and returns it with phone numbers, payment / transaction ids and emails
masked. There is deliberately no way to list conversations from here.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.modules.bot.services import conversation_log_service
from app.modules.pages.services import page_service
from app.shared import conversation_code as codes
from app.shared.pii_mask import mask_text

_ENTRY_FIELDS = ("ts", "dir", "path", "used_llm", "cost_usd", "cost_bdt", "trace")


def _page_key(page) -> str:
    return page.page_username or page.page_name or str(page.id)


def find(db: Session, code: str):
    """(page, psid) for a valid, still existing code; None otherwise."""
    if not codes.is_code(code):
        return None
    for page in page_service.list_pages(db):
        for psid in conversation_log_service.psid_folders(_page_key(page)):
            if codes.codes_equal(codes.conversation_code(page.id, psid), code):
                return page, psid
    return None


def read(db: Session, code: str, offset: int = 0, limit: int = 500) -> dict | None:
    found = find(db, code)
    if found is None:
        return None
    page, psid = found
    result = conversation_log_service.get_entries(_page_key(page), psid, offset=offset, limit=limit)
    items = []
    for entry in result["items"]:
        item = {k: entry.get(k) for k in _ENTRY_FIELDS if k in entry}
        item["text"] = mask_text(entry.get("text"))
        items.append(item)
    return {
        "code": code,
        "page_name": page.page_name,
        "page_username": page.page_username,
        "total": result["total"],
        "masked": True,
        "items": items,
    }
