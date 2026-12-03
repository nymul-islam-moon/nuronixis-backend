"""Pipeline stages: entry gates."""
from __future__ import annotations



from app.integrations import live_inbox
from app.shared import llm_cost_tracker
from app.modules.bot.services import tester_context
from app.modules.bot.messages import msg

from ..gates import _gated_reply_for, _llm_gate_check
from ..send import send_text_message
from app.shared.log_redact import mask_psid
from .common import _MAX_INBOUND_HARD_CHARS, logger


async def bot_off_gate(ctx) -> bool:
    page = ctx.page
    page_id = ctx.page_id

    # The bot was turned off (admin, manager or page owner): it does nothing at all. The page owner
    # answers by hand in the inbox. A Bot Tester dry run is not stopped.
    if not tester_context.active() and (page.bot_off_by or []):
        logger.warning(f"[BOT OFF] message dropped page={page_id} off_by={page.bot_off_by}")
        llm_cost_tracker.set_path("gated:bot_off")
        return True
    return False


async def owner_hold_gate(ctx) -> bool:
    # Stop replies: the page owner is writing to this customer (from the panel or in Messenger), so the bot is
    # silent for 10 minutes after the owner's last message. No answer at all, and the customer is told nothing.
    # A Bot Tester dry run is not stopped.
    if not tester_context.active() and live_inbox.bot_is_silenced(ctx.page_id, ctx.sender_psid):
        logger.info(f"[OWNER HOLD] message not answered page={ctx.page_id} psid={mask_psid(ctx.sender_psid)}")
        llm_cost_tracker.set_path("gated:owner_hold")
        return True
    return False


async def subscription_gate(ctx) -> bool:
    access_token = ctx.access_token
    db = ctx.db
    page = ctx.page
    page_id = ctx.page_id
    sender_psid = ctx.sender_psid

    # LLM pre-flight gate: check if LLM is enabled + subscription active.
    # If not, send a single canned Bangla reply and stop.
    if tester_context.active():
        gate_ok, gate_reason = True, "tester_dry_run"
        tester_context.trace("gates", skipped=True, note="Meta, LLM and subscription gates are not applied in a dry run")
    else:
        gate_ok, gate_reason = _llm_gate_check(db, page)
    if not gate_ok:
        logger.warning(f"[GATE BLOCKED] page={page_id} psid={mask_psid(sender_psid)} reason={gate_reason}")
        llm_cost_tracker.set_path(f"gated:{gate_reason}")
        if gate_reason == "meta_disconnected":
            return True  # no usable token — stay silent
        reply_text = _gated_reply_for(db, page, gate_reason)
        await send_text_message(sender_psid, reply_text, page_id, access_token)
        return True
    return False


async def hard_length_gate(ctx) -> bool:
    access_token = ctx.access_token
    message = ctx.message
    page_id = ctx.page_id
    sender_psid = ctx.sender_psid

    # Absolute hard ceiling — applies to every inbound message, form or
    # not, before any parsing runs. This is the actual DoS backstop;
    # nothing past this point does a single regex scan or DB write.
    raw_text = message.get("text") or ""
    if len(raw_text) > _MAX_INBOUND_HARD_CHARS:
        logger.warning(f"[GATE BLOCKED] page={page_id} psid={mask_psid(sender_psid)} reason=message_too_long len={len(raw_text)}")
        llm_cost_tracker.set_path("gated:message_too_long")
        await send_text_message(sender_psid, msg.get("input.message_too_long"), page_id, access_token)
        return True
    return False
