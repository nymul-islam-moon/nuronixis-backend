"""The bot's off-list: admin, manager and page owner can each turn the bot off.

`pages.bot_off_by` holds the roles that turned it off. The bot answers only when the subscription side
(`llm_enabled`) is on AND the list is empty. Each role adds or removes only its own entry; the panel shows the
lowest level present (page owner, then manager, then admin). While the list is not empty the bot does nothing at
all for every customer: the page owner handles them by hand in the inbox.
"""
from __future__ import annotations

import uuid

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.modules.pages.repositories import page_repo

ROLES = ("admin", "manager", "page")
SHOWN_FIRST = ("page", "manager", "admin")          # lowest level first

_WHO_FOR_OWNER = {"page": "you", "manager": "your manager", "admin": "the admin"}
_WHO_PLAIN = {"page": "the page owner", "manager": "the manager", "admin": "the admin"}


def off_by(page: models.Page) -> list[str]:
    return [r for r in ROLES if r in (page.bot_off_by or [])]


def is_active(page: models.Page) -> bool:
    return bool(page.llm_enabled) and not off_by(page)


def shown_reason(page: models.Page) -> str | None:
    """The lowest level that turned the bot off, or None."""
    present = off_by(page)
    return next((r for r in SHOWN_FIRST if r in present), None)


def state(page: models.Page, viewer: str = "page") -> dict:
    reason = shown_reason(page)
    who = (_WHO_FOR_OWNER if viewer == "page" else _WHO_PLAIN).get(reason) if reason else None
    return {
        "active": is_active(page),
        "off_by": off_by(page),
        "shown_reason": reason,
        "message": f"The bot was turned off by {who}." if who else None,
    }


def _set(db: Session, page_id: uuid.UUID, role: str, off: bool) -> models.Page:
    if role not in ROLES:
        raise ValueError(role)
    page = page_repo.get_by_id(db, page_id)
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    roles = [r for r in off_by(page) if r != role]
    if off:
        roles.append(role)
    return page_repo.set_bot_off_by(db, page, roles)


def turn_off(db: Session, page_id: uuid.UUID, role: str) -> models.Page:
    return _set(db, page_id, role, True)


def turn_on(db: Session, page_id: uuid.UUID, role: str) -> models.Page:
    return _set(db, page_id, role, False)
