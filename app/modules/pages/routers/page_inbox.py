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
def list_customers(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    """Customers of the last 24 hours, each with `rules_on`: the rules that are on for them."""
    customers = inbox_service.list_customers(page, db)
    return ok({"count": len(customers), "customers": customers}, "Customers retrieved.")


@router.get("/{psid}", response_model=ApiResponse)
def get_chat(psid: str, page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    """The conversation, with `rules`: Slow replies, Stop replies and Waiting for you, each on or off."""
    return ok(inbox_service.get_chat(page, psid, db), "Conversation retrieved.")


@router.post("/{psid}/rules/{key}", response_model=ApiResponse)
def set_rule(psid: str, key: str, body: schemas.InboxRule, page: models.Page = Depends(auth.get_current_page),
             db: Session = Depends(get_db)):
    """Switch one rule on or off for this customer: slow (Slow replies), stop (Stop replies, 10 minutes),
    waiting (Waiting for you: can only be switched off)."""
    return ok(inbox_service.set_rule(db, page, psid, key, body.on), "Rule updated.")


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


@router.delete("/{psid}", response_model=ApiResponse)
def delete(psid: str, page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    """Delete everything about this customer except their orders; their next message starts fresh."""
    inbox_service.delete(db, page, psid)
    return ok({"deleted": True}, "Customer deleted.")
