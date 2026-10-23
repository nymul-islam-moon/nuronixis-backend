"""AI engine: one decision per free-text customer message.

The orchestrator calls handle() only for messages that are NOT system commands
(see command_gate). handle() finds candidate products with the existing search,
builds the context, asks the AI for one structured decision, validates it and
carries it out (executor). On any AI failure it reports "not handled" so the
orchestrator falls back to the classic pipeline for that message.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from app.core.settings import settings
from app.integrations.openai_client import CircuitOpenError, call_openai, get_client_with_timeout
from app.modules.bot.messages import msg
from app.modules.bot.repositories import conversation_session_repo
from app.modules.bot.services import intent, query_analyzer, tester_context
from app.modules.bot.services.ai import context as ai_context
from app.modules.bot.services.ai import decision as ai_decision
from app.modules.bot.services.ai import executor
from app.modules.bot.services.messenger.formatting import backorder_context
from app.modules.bot.services.messenger.replies import _serialize_product
from app.modules.bot.services.messenger.send import send_text_message
from app.modules.catalog.services import product_service
from app.modules.catalog.services.search import cascade as search
from app.shared import llm_cost_tracker

logger = logging.getLogger(__name__)

MODEL = "gpt-4o-mini"


@dataclass
class Outcome:
    replied: bool                       # the customer already got an answer
    rewrite_text: str | None = None     # continue through an existing command with this text


def engine_for() -> str:
    """"ai" or "classic": a Bot Tester run may choose, otherwise the server setting."""
    run = tester_context.current()
    if run is not None and run.engine in ("ai", "classic"):
        return run.engine
    return "ai" if settings.BOT_ENGINE == "ai" else "classic"


async def _candidates(db, page_id, query: str, **filters) -> list[dict]:
    try:
        result = await search.search_products(db, page_id, query, limit=ai_context.MAX_CANDIDATES, **filters)
    except Exception as exc:  # noqa: BLE001 — search trouble must not stop the reply
        logger.warning("[AI] candidate search failed: %s", type(exc).__name__)
        return []
    return list(result.get("results") or [])


def _call_llm(system_prompt: str, user_message: str) -> str:
    response = call_openai(
        lambda: get_client_with_timeout().chat.completions.create(
            model=MODEL,
            messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_message}],
            response_format={"type": "json_object"},
            temperature=0.1,
            max_tokens=500,
        ),
        critical=True,
    )
    usage = getattr(response, "usage", None)
    llm_cost_tracker.record_llm(MODEL, getattr(usage, "prompt_tokens", 0) or 0,
                                getattr(usage, "completion_tokens", 0) or 0)
    return response.choices[0].message.content or ""


async def _decide(db, page, session_row, text, candidates, verticals, *, second_pass=False):
    """(decision, allowed ids, context) — decision is None when the answer is unusable."""
    context, allowed = ai_context.build(db, page, session_row, text, candidates, backorder_context())
    raw = await asyncio.to_thread(
        _call_llm, ai_decision.build_system_prompt(verticals, second_pass=second_pass),
        ai_decision.build_user_message(context),
    )
    return ai_decision.parse(raw, allowed, verticals), allowed, context


async def handle(*, db, page, session_row, psid: str, page_id: str, access_token: str, text: str) -> Outcome:
    session_info = intent.get_or_update_session(db, psid, page.id, "product_search")
    session_row = conversation_session_repo.get_for_psid(db, psid, page.id)
    verticals = query_analyzer.resolve_page_verticals(db, page.id)

    try:
        candidates = await _candidates(db, page.id, text)
        tester_context.trace("ai_candidates", names=[c.get("product_name") for c in candidates])
        decision, allowed, _ctx = await _decide(db, page, session_row, text, candidates, verticals)

        if decision is not None and decision.action == "search_again" and decision.search:
            s = decision.search
            more = await _candidates(
                db, page.id, s["query"], min_price=s["min_price"], max_price=s["max_price"],
                attributes=s["attributes"] or None, vertical_hint=s["vertical_hint"],
            )
            tester_context.trace("ai_search_again", query=s["query"], names=[c.get("product_name") for c in more])
            decision, allowed, _ctx = await _decide(db, page, session_row, text, more, verticals, second_pass=True)
            if decision is not None and decision.action == "search_again":
                decision.action = "ask_clarify"
    except CircuitOpenError:
        llm_cost_tracker.set_path("ai:backoff")
        await send_text_message(psid, msg.get("system.backoff"), page_id, access_token)
        return Outcome(replied=True)
    except Exception as exc:  # noqa: BLE001 — never lose the customer's message
        logger.warning("[AI] decision failed, using the classic pipeline: %s", type(exc).__name__)
        tester_context.trace("ai_fallback", reason=type(exc).__name__)
        return Outcome(replied=False)

    if decision is None:
        tester_context.trace("ai_fallback", reason="unusable answer")
        return Outcome(replied=False)

    tester_context.trace(
        "ai_decision", action=decision.action, label=decision.label, language=decision.language,
        products=decision.products, hint=decision.hint, say=decision.say,
    )
    ids = list(dict.fromkeys(decision.products + [h["product"] for h in decision.hint]))
    products = {str(r.id): _serialize_product(r) for r in product_service.sellable_by_ids(db, page.id, ids)}

    done = await executor.execute(
        db=db, page=page, session_row=session_row, psid=psid, page_id=page_id, access_token=access_token,
        decision=decision, products=products, text=text, is_new_session=session_info["is_new_session"],
    )
    if done.rewrite_text is not None:
        return Outcome(replied=False, rewrite_text=done.rewrite_text)

    session_row = conversation_session_repo.get_for_psid(db, psid, page.id)
    if session_row is not None:
        conversation_session_repo.append_turns(db, session_row, [("user", text), ("bot", done.bot_turn)])
    return Outcome(replied=True)
