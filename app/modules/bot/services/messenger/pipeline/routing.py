"""Pipeline stages: routing."""
from __future__ import annotations



from app.shared import llm_cost_tracker
from app.modules.bot.repositories import conversation_session_repo
from app.modules.customers.services import flag_service
from app.modules.catalog.services import product_service
from app.modules.bot.services import tester_context
from app.integrations import chat_memory
from app.modules.bot.messages import msg

from .. import cart_codes
from app.modules.bot.services.ai import command_gate, engine as ai_engine
from ..replies import _reply_with_direct_product, _serialize_product
from ..send import send_text_message
from app.shared.log_redact import mask_psid, summarize_text
from .common import logger


async def waiting_customer_stage(ctx) -> bool:
    access_token = ctx.access_token
    db = ctx.db
    page = ctx.page
    page_id = ctx.page_id
    sender_psid = ctx.sender_psid
    text = ctx.text

    # A customer waiting for an expert: no AI answers and no product replies, only system commands
    # (checkout, cart lines, order code). They get one short static message every 6 hours.
    _waiting = flag_service.handoff_active(db, page.id, sender_psid)
    if _waiting and not (
        command_gate.system_command(text) or command_gate.parse_code_command(text)
        or command_gate.parse_remove_by_name(text)
    ):
        llm_cost_tracker.set_path("gated:handoff")
        notice_due = flag_service.handoff_message_seen(db, page.id, sender_psid, text)
        if notice_due:
            await send_text_message(sender_psid, msg.get("handoff.still_waiting"), page_id, access_token)
        return True
    return False


async def direct_name_stage(ctx) -> bool:
    access_token = ctx.access_token
    db = ctx.db
    page = ctx.page
    page_id = ctx.page_id
    sender_psid = ctx.sender_psid
    text = ctx.text

    # B0 — direct exact-name resolver on the RAW customer text,
    # before the query analyzer ever touches it. Fixes a real bug:
    # the analyzer's job is to "clean up" vague queries (e.g. "red
    # saree size m" -> query="saree"), and for a catalog whose
    # naming convention is "Name - Variant (size/unit)" — this
    # page's products all look like "Apples - Fuji (2kg/L)" — the
    # analyzer has no structured home for the size/unit qualifier
    # and can strip it, occasionally down to almost nothing (seen
    # live: a customer typed a product name character-for-character
    # and the analyzer's rewrite embedded down to a single token,
    # so the search found nothing even though the product was live
    # on the page). Checking the raw text FIRST means a customer
    # who names a product exactly always gets it, regardless of
    # what any downstream rewrite would have done — the analyzer
    # only ever runs when this direct check misses. Same guard
    # rails as B1 below (single line, sane length) and the same
    # shared reply helper, so behavior (wishlist-first, session
    # update, log tag) is identical either way.
    _direct_needle_raw = (text or "").strip()
    if _direct_needle_raw and "\n" not in _direct_needle_raw and 3 <= len(_direct_needle_raw) <= 120:
        _direct_hit_raw = product_service.get_by_name_for_page(db, page.id, _direct_needle_raw)
        if _direct_hit_raw is not None and _direct_hit_raw.review_status == "live":
            await _reply_with_direct_product(
                db, page, sender_psid, page_id, access_token,
                _serialize_product(_direct_hit_raw),
                header=msg.get("header.found_yes"),
                log_tag="direct_name_raw",
            )
            return True
    return False


async def command_routing_stage(ctx) -> bool:
    _ai_tried = ctx._ai_tried
    access_token = ctx.access_token
    db = ctx.db
    page = ctx.page
    page_id = ctx.page_id
    sender_psid = ctx.sender_psid
    session_row = ctx.session_row
    text = ctx.text
    try:

        # System commands (Place Order, an order code, `Product name (qty)` lines)
        # are handled by the code below with no AI at all. Every other message
        # gets ONE AI decision (see bot/services/ai).
        # Product-code commands ("104 1kg 2", "remove rice") are answered without the AI too.
        _code_cmd = cart_codes.resolve(db, page, session_row, text)
        if _code_cmd is not None and _code_cmd.reply is not None:
            llm_cost_tracker.set_path("intent:cart_code")
            logger.info(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=cart_code reply={summarize_text(_code_cmd.reply)}")
            await send_text_message(sender_psid, _code_cmd.reply, page_id, access_token)
            return True
        if _code_cmd is not None and _code_cmd.rewrite is not None:
            text = _code_cmd.rewrite
        _command = command_gate.system_command(text)
        tester_context.trace("command_gate", command=_command)
        _ai_tried = False
        if _command is None:
            _ai_tried = True
            _ai = await ai_engine.handle(
                db=db, page=page, session_row=session_row, psid=sender_psid,
                page_id=page_id, access_token=access_token, text=text,
            )
            if _ai.replied:
                return True
            if _ai.rewrite_text is None:
                # The AI could not be used for this message: say so, never go silent.
                llm_cost_tracker.set_path("ai:unavailable")
                await send_text_message(sender_psid, msg.get("error.generic"), page_id, access_token)
                return True
            text = _ai.rewrite_text          # an order wish: "Place Order"
            session_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)

        # B1 — append the current inbound turn to session.recent_turns so the
        # AI has the chat so far on the next message (last MAX_TURNS turns of
        # both sides). Messages the AI answers are recorded by the engine.
        if session_row is not None:
            chat_memory.append_turns(page.id, sender_psid, [("user", text)])
        return False
    finally:
        ctx._ai_tried = _ai_tried
        ctx.session_row = session_row
        ctx.text = text


async def ai_fallback_stage(ctx) -> bool:
    _ai_tried = ctx._ai_tried
    access_token = ctx.access_token
    db = ctx.db
    page = ctx.page
    page_id = ctx.page_id
    sender_psid = ctx.sender_psid
    session_row = ctx.session_row
    text = ctx.text

    # A command that matched nothing (for example an 11-digit number that is no
    # order) is ordinary text after all: one AI decision. Anything else that
    # reaches this point gets a neutral reply instead of silence.
    _ai = None if _ai_tried else await ai_engine.handle(
        db=db, page=page, session_row=session_row, psid=sender_psid,
        page_id=page_id, access_token=access_token, text=text,
    )
    if _ai is not None and _ai.replied:
        return True
    reply = msg.get("ai.place_order_hint") if (_ai is not None and _ai.rewrite_text is not None) else msg.get("error.generic")
    await send_text_message(sender_psid, reply, page_id, access_token)
    return True
    return False
