"""Page panel: the page owner turns the bot off or on — /api/page/bot.

The owner's entry in `pages.bot_off_by` is separate from the admin's and the manager's (see
pages/services/bot_switch_service): the owner can only remove their own entry.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.modules.pages.services import bot_switch_service

router = APIRouter(prefix="/api/page/bot", tags=["page-bot"])


class BotOff(BaseModel):
    off: bool


@router.get("")
def get_bot(page: models.Page = Depends(auth.get_current_page)):
    return ok(bot_switch_service.state(page), "Bot status retrieved.")


@router.put("")
def set_bot(body: BotOff, page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    page = (bot_switch_service.turn_off if body.off else bot_switch_service.turn_on)(db, page.id, "page")
    return ok(bot_switch_service.state(page),
              "Bot turned off. You answer your customers by hand in the inbox." if body.off
              else "Bot turned on.")
