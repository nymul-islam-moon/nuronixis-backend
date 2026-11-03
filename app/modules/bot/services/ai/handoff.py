"""Hand a conversation to an expert: the customer gets one calm message, then the bot stays silent for them
(see customers/services/flag_service). The words never say that a bot is talking."""
from __future__ import annotations

from app.integrations import customer_behavior as behavior
from app.modules.bot.messages import msg
from app.modules.bot.services import tester_context
from app.modules.bot.services.messenger.send import send_text_message
from app.modules.customers.services import flag_service


async def hand_over(db, page, psid: str, page_id: str, access_token: str, reason: str, text: str,
                    message_key: str = "handoff.wait") -> None:
    """Send the waiting message and put the customer on the owner's waiting list. A dry run (Bot Tester)
    writes nothing."""
    if not tester_context.active():
        flag_service.start_handoff(db, page.id, psid, reason, text)
        behavior.forget(page.id, psid)            # the count of bad pairs starts over
    tester_context.trace("handoff", reason=reason)
    await send_text_message(psid, msg.get(message_key), page_id, access_token)
