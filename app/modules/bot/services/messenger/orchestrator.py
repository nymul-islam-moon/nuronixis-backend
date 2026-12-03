"""The Messenger entry point.

One incoming event is handed to a chain of small stages (`pipeline/`): each stage either answers the message
(and returns True) or passes it on (returns False). The order is in `pipeline/chain.py`: the gates first (bot off,
owner flag, subscription, length), then links and attachments, then for text the order form, the waiting
customer, product names, commands, the AI, and the cart/checkout commands.
"""
import logging

from app.core.database import SessionLocal
from app.integrations import customer_behavior
from app.modules.customers.services import waiting_service
from app.modules.bot.messages import msg
from app.modules.bot.repositories import conversation_session_repo
from app.modules.pages.services import page_service
from app.shared import llm_cost_tracker
from app.shared.log_redact import mask_psid, summarize_event

from .formatting import set_backorder_context
from .pipeline.chain import ENTRY_STAGES, TEXT_STAGES
from .pipeline.common import _wq_backorder_on
from .pipeline.context import MessageContext
from .send import send_text_message

logger = logging.getLogger(__name__)


def _renew_customer_rules(db, page_id, psid: str) -> None:
    """The customer wrote: every rule on them (Slow replies, Waiting for you) lasts 24 hours from now, Meta's
    reply window. Never blocks the message."""
    try:
        customer_behavior.touch(page_id, psid)
    except Exception:  # noqa: BLE001 — Redis trouble: the rule simply ends sooner
        pass
    try:
        waiting_service.renew(db, page_id, psid)
    except Exception:  # noqa: BLE001
        db.rollback()


async def process_messaging_event(event: dict, page_id: str):
    """Handle a single Messenger webhook event: media attachments, text
    (incl. test-bot commands and product search), or postbacks. Skips echoes
    of our own outgoing messages.

    Every reply is sent with the page/customer resolved from the DB via
    page_id — no .env fallback. A page_id with no matching Page row means the
    message came in on a page this platform doesn't have a customer for; it's
    logged and dropped rather than guessing which credentials to use."""
    logger.info(f"[WEBHOOK EVENT] {summarize_event(event)}")

    sender_psid = (event.get("sender") or {}).get("id")
    if not sender_psid:
        return

    message = event.get("message") or {}
    if message.get("is_echo"):
        return

    db = SessionLocal()
    _err_access_token = None
    try:
        page = page_service.get_page_by_meta_id(db, page_id)
        if not page:
            logger.warning(f"[WEBHOOK] Unregistered page_id={page_id} — message dropped")
            return
        access_token = page.meta_page_access_token
        _err_access_token = access_token
        # Stock-0 products read as "pre-order" or "stock out" in every reply
        # for this message, depending on the page's backorder setting.
        set_backorder_context(_wq_backorder_on(db, page.id))
        _renew_customer_rules(db, page.id, sender_psid)

        llm_cost_tracker.start_event(
            customer_id=None,
            page_id=page_id,
            psid=sender_psid,
            inbound_text=message.get("text"),
            mid=message.get("mid"),
        )

        ctx = MessageContext(event=event, page_id=page_id, db=db, sender_psid=sender_psid, message=message,
                             page=page, access_token=access_token)
        for stage in ENTRY_STAGES:
            if await stage(ctx):
                return

        # CASE B — text (product search, follow-ups, business info)
        if message.get("text"):
            ctx.text = message["text"]
            ctx.session_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
            for stage in TEXT_STAGES:
                if await stage(ctx):
                    return
            return

        # CASE C — postback (unchanged)
        if event.get("postback"):
            payload = event["postback"].get("payload")
            await send_text_message(sender_psid, f"Postback received: {payload}", page_id, access_token)
    except Exception as _exc:
        logger.error(f"[UNHANDLED ERROR] psid={mask_psid(sender_psid)} page={page_id} error={_exc}", exc_info=True)
        if sender_psid and _err_access_token:
            try:
                await send_text_message(
                    sender_psid,
                    msg.get("error.generic"),
                    page_id, _err_access_token,
                )
            except Exception:
                pass
    finally:
        db.close()
