"""Page panel: the live Messages screen — /api/page/inbox/*."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app import models, schemas
from app.core import auth
from app.core.api_response import ApiResponse, ok
from app.core.database import get_db
from app.modules.pages.services import inbox_service

router = APIRouter(prefix="/api/page/inbox", tags=["page-inbox"])


@router.get("", response_model=ApiResponse)
def list_customers(page: models.Page = Depends(auth.get_current_page)):
    customers = inbox_service.list_customers(page)
    return ok({"count": len(customers), "customers": customers}, "Customers retrieved.")


@router.get("/{psid}", response_model=ApiResponse)
def get_chat(psid: str, page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    """The conversation, with `rules`: everything that stops or limits the bot for this customer now."""
    return ok(inbox_service.get_chat(page, psid, db), "Conversation retrieved.")


@router.post("/{psid}/rules/{key}/undo", response_model=ApiResponse)
def undo_rule(psid: str, key: str, page: models.Page = Depends(auth.get_current_page),
              db: Session = Depends(get_db)):
    """Lift one rule (waiting, flagged, restricted, behaviour, paused): the bot answers this customer again."""
    return ok(inbox_service.undo_rule(db, page, psid, key), "Done. The bot answers this customer again.")


@router.post("/{psid}/reply", response_model=ApiResponse)
def reply(psid: str, body: schemas.InboxReply, page: models.Page = Depends(auth.get_current_page),
          db: Session = Depends(get_db)):
    return ok(inbox_service.reply(db, page, psid, body.text), "Message sent.")


@router.post("/{psid}/typing", response_model=ApiResponse)
def typing(psid: str, body: schemas.InboxTyping, page: models.Page = Depends(auth.get_current_page)):
    """The owner is typing (on: true) or stopped (on: false): Messenger shows the customer "typing…"."""
    return ok(inbox_service.typing(page, psid, body.on), "Typing signal.")


@router.post("/{psid}/seen", response_model=ApiResponse)
def seen(psid: str, page: models.Page = Depends(auth.get_current_page)):
    """The owner opened the conversation: Messenger shows the customer their messages were seen."""
    return ok(inbox_service.mark_seen(page, psid), "Seen signal.")


@router.post("/{psid}/pause", response_model=ApiResponse)
def pause(psid: str, body: schemas.InboxPause, page: models.Page = Depends(auth.get_current_page)):
    return ok(inbox_service.pause(page, psid, body.minutes), "The bot is paused for this customer.")


@router.post("/{psid}/resume", response_model=ApiResponse)
def resume(psid: str, page: models.Page = Depends(auth.get_current_page)):
    return ok(inbox_service.resume(page, psid), "The bot answers this customer again.")


@router.delete("/{psid}", response_model=ApiResponse)
def delete(psid: str, page: models.Page = Depends(auth.get_current_page)):
    inbox_service.delete(page, psid)
    return ok({"deleted": True}, "Conversation deleted.")
