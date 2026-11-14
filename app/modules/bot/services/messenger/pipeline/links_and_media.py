"""Pipeline stages: links and media."""
from __future__ import annotations



from app.shared import llm_cost_tracker
from app.modules.pages.services import page_service
from app.modules.catalog.services import product_service
from app.modules.bot.messages import msg

from ..catalog import _collect_urls
from ..replies import _reply_with_direct_product, _serialize_product
from ..send import send_text_message
from app.shared.log_redact import mask_psid, summarize_text
from .common import logger


async def post_link_stage(ctx) -> bool:
    access_token = ctx.access_token
    db = ctx.db
    message = ctx.message
    page = ctx.page
    page_id = ctx.page_id
    sender_psid = ctx.sender_psid

    # S8.C6 — CustomerProfile removed. Nothing to eager-create; the bot
    # keys everything on (page_id, psid) directly. Orders will snapshot
    # customer name / phone / address when the S8.M10 form parser lands.

    # URL-first short-circuit — Facebook wraps a shared post URL as a
    # link-preview attachment, so we need to try the URL lookup BEFORE
    # the attachment-redirect fires. Text URLs are also covered here so
    # the pure-text path benefits from the same "not found on this page"
    # reply instead of falling through to intent classification.
    _incoming_urls = _collect_urls(message)
    if _incoming_urls:
        for _url in _incoming_urls:
            _linked = product_service.find_by_post_link_for_page(db, page.id, _url)
            if _linked is not None:
                await _reply_with_direct_product(
                    db, page, sender_psid, page_id, access_token,
                    _serialize_product(_linked),
                    header=msg.get("header.url_matched"),
                    log_tag="url",
                )
                return True

        # URL(s) present but no product matched → tell the customer their
        # link isn't in this page's catalog. Beats a generic "type it out"
        # redirect when we know exactly what they meant.
        llm_cost_tracker.set_path("intent:post_link_no_match")
        _page_reload = page_service.get_page(db, page.id)
        _catalog_url = None
        if _page_reload:
            _catalog_url = _page_reload.page_url or (
                f"https://facebook.com/{_page_reload.meta_page_id}" if _page_reload.meta_page_id else None
            )
        reply = msg.get("product.link_not_found_base")
        if _catalog_url:
            reply += msg.get("product.link_not_found_catalog_suffix", url=_catalog_url)
        logger.info(f"[REPLY] to={mask_psid(sender_psid)} intent=post_link_no_match urls={len(_incoming_urls)} reply={summarize_text(reply)}")
        await send_text_message(sender_psid, reply, page_id, access_token)
        return True
    return False


async def attachment_stage(ctx) -> bool:
    access_token = ctx.access_token
    message = ctx.message
    page_id = ctx.page_id
    sender_psid = ctx.sender_psid

    # CASE A — incoming media attachment(s): no longer downloaded/stored,
    # every type gets the same polite text-redirect (cost-saving decision).
    # No intent to classify here, so no session write — just a read-only
    # language lookup for a PSID that already switched to English earlier.
    if message.get("attachments"):
        llm_cost_tracker.set_path("attachment_redirect")
        reply = msg.get("attachment.redirect")
        for attachment in message["attachments"]:
            att_type = attachment.get("type")
            logger.info(f"[REPLY] to={mask_psid(sender_psid)} query={att_type!r} intent=attachment_redirect reply={summarize_text(reply)}")
            await send_text_message(sender_psid, reply, page_id, access_token)
        return True
    return False
