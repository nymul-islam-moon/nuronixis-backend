"""Page panel: pause or resume the bot for the whole page — /api/page/bot.

The admin's switch (llm_enabled, also switched off by the subscription state) is separate: the bot answers only
when that is on AND the owner has not paused it.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.modules.pages.services import page_service

router = APIRouter(prefix="/api/page/bot", tags=["page-bot"])


class BotPause(BaseModel):
    paused: bool


def _state(page: models.Page) -> dict:
    return {"active": bool(page.llm_enabled and not page.bot_paused), "paused": bool(page.bot_paused),
            "admin_enabled": bool(page.llm_enabled)}


@router.get("")
def get_bot(page: models.Page = Depends(auth.get_current_page)):
    return ok(_state(page), "Bot status retrieved.")


@router.put("")
def set_bot(body: BotPause, page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    page = page_service.set_bot_paused(db, page.id, body.paused)
    return ok(_state(page), "Bot paused. Customers get a short \"please wait\" message." if body.paused
              else "Bot is answering your customers again.")
