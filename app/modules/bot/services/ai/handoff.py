"""Hand a conversation to the Page owner ("Waiting for you"): the customer gets one calm message, then the bot
holds for them until the owner replies (see customers/services/waiting_service)."""
from __future__ import annotations

from app.modules.bot.messages import msg
from app.modules.bot.services import tester_context
from app.modules.bot.services.messenger.send import send_text_message
from app.modules.customers.services import waiting_service


async def hand_over(db, page, psid: str, page_id: str, access_token: str, reason: str, text: str,
                    message_key: str = "handoff.wait") -> None:
    """Send the waiting message and put the customer on the owner's waiting list. A dry run (Bot Tester)
    writes nothing."""
    if not tester_context.active():
        waiting_service.start(db, page.id, psid, reason, text)
    tester_context.trace("handoff", reason=reason)
    await send_text_message(psid, msg.get(message_key), page_id, access_token)
