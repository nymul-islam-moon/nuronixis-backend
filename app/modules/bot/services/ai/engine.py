"""AI engine: one decision per free-text customer message.

The orchestrator calls handle() only for messages that are NOT system commands
(see command_gate). handle() finds candidate products with the existing search,
builds the context, asks the AI for one structured decision, validates it and
carries it out (executor). On any AI failure it reports "not handled" so the
orchestrator falls back for that message.

Behaviour levels (integrations/customer_behavior) change how a customer is
answered, never whether a real question is: noisy and abusive customers get a
cheap "what kind of message is this" call first, and only real shopping gets the
full path. Past the Page's daily AI budget everyone is answered in that light
mode, with a plain product search instead of the AI decision.
"""
from __future__ import annotations

import asyncio
import json
import os
import logging
from dataclasses import dataclass

from app.integrations import customer_behavior as behavior
from app.integrations.openai_client import CircuitOpenError, call_openai, get_client_with_timeout
from app.modules.bot.messages import msg
from app.modules.bot.repositories import conversation_session_repo
from app.modules.bot.services import intent, query_analyzer, query_match, tester_context
from app.modules.bot.services.ai import context as ai_context
from app.modules.bot.services.ai import decision as ai_decision
from app.modules.bot.services.ai import executor
from app.modules.bot.services.messenger.formatting import backorder_context
from app.modules.bot.services.messenger.replies import _serialize_product
from app.modules.bot.services.messenger.send import free_replies, send_text_message
from app.modules.catalog.services import product_service
from app.modules.catalog.services.search import cascade as search
from app.shared import llm_cost_tracker

logger = logging.getLogger(__name__)

MODEL = "gpt-4o-mini"
_OFF_TOPIC_LABELS = ("off_topic", "teasing")


@dataclass
class Outcome:
    replied: bool                       # the customer already got an answer
    rewrite_text: str | None = None     # continue through an existing command with this text


async def _candidates(db, page_id, query: str, **filters) -> list[dict]:
    try:
        result = await search.search_products(db, page_id, query, limit=ai_context.MAX_CANDIDATES, **filters)
    except Exception as exc:  # noqa: BLE001 — search trouble must not stop the reply
        logger.warning("[AI] candidate search failed: %s", type(exc).__name__)
        return []
    return list(result.get("results") or [])


# The AI decision sends about 2,000 prompt tokens, so it needs more room than the 2 s used for the
# small calls elsewhere (an expired call counts as a failure and can open the OpenAI breaker).
AI_DECISION_TIMEOUT_S = float(os.getenv("AI_DECISION_TIMEOUT_S", "10"))
AI_DECISION_RETRIES = 1


def _call_llm(system_prompt: str, user_message: str, max_tokens: int = 500) -> tuple[str, int, int]:
    response = call_openai(
        lambda: get_client_with_timeout(AI_DECISION_TIMEOUT_S, AI_DECISION_RETRIES).chat.completions.create(
            model=MODEL,
            messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_message}],
            response_format={"type": "json_object"},
            temperature=0.1,
            max_tokens=max_tokens,
        ),
        critical=True,
    )
    usage = getattr(response, "usage", None)
    prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
    completion_tokens = getattr(usage, "completion_tokens", 0) or 0
    llm_cost_tracker.record_llm(MODEL, prompt_tokens, completion_tokens)
    return response.choices[0].message.content or "", prompt_tokens, completion_tokens


async def _ask(page, system_prompt: str, user_message: str, max_tokens: int = 500) -> str:
    raw, pt, ct = await asyncio.to_thread(_call_llm, system_prompt, user_message, max_tokens)
    await asyncio.to_thread(behavior.add_cost, page.id, behavior.cost_of(pt, ct))   # daily budget
    return raw


async def _decide(db, page, session_row, text, candidates, verticals, *, level="normal", second_pass=False):
    """(decision, allowed ids) — decision is None when the answer is unusable."""
    context, allowed = ai_context.build(db, page, session_row, text, candidates, backorder_context(), level)
    raw = await _ask(
        page, ai_decision.build_system_prompt(verticals, second_pass=second_pass), ai_decision.build_user_message(context),
    )
    return ai_decision.parse(raw, allowed, verticals), allowed


async def _light(page, session_row, text) -> dict | None:
    turns = [{"who": t.get("role"), "text": t.get("text")} for t in ((session_row.recent_turns or [])[-2:] if session_row else [])]
    raw = await _ask(page, ai_decision.build_light_prompt(),
                     json.dumps({"recent_turns": turns, "message": text}, ensure_ascii=False), max_tokens=120)
    return ai_decision.parse_light(raw)


async def _remember(db, page, psid, text, bot_turn) -> None:
    row = conversation_session_repo.get_for_psid(db, psid, page.id)
    if row is not None:
        conversation_session_repo.append_turns(db, row, [("user", text), ("bot", bot_turn)])


async def _answer_light(db, page, session_row, psid, page_id, access_token, text, light, level, is_new_session) -> Outcome:
    """A non-shopping message in light mode: one short polite reply."""
    kind = light["kind"]
    d = ai_decision.Decision(action={"greeting": "greeting", "complaint": "complaint"}.get(kind, "small_talk"),
                             say=light["say"], label=light["label"])
    free = level != "normal" and light["label"] in _OFF_TOPIC_LABELS
    with free_replies() if free else _nullcontext():
        done = await executor.execute(db=db, page=page, session_row=session_row, psid=psid, page_id=page_id,
                                      access_token=access_token, decision=d, products={}, text=text,
                                      is_new_session=is_new_session)
    await _remember(db, page, psid, text, done.bot_turn)
    return Outcome(replied=True)


class _nullcontext:
    def __enter__(self): return None
    def __exit__(self, *a): return False


async def _answer_degraded(db, page, session_row, psid, page_id, access_token, text, is_new_session,
                           *, only_if_found: bool = False) -> Outcome:
    """The AI is not used (daily budget used up, or it failed): answer with the plain product search.
    With only_if_found, say nothing when the search finds no product so the caller can send its own text."""
    cands = await _candidates(db, page.id, text)
    tester_context.trace("ai_degraded", candidates=[c.get("product_name") for c in cands])
    if only_if_found and not cands:
        return Outcome(replied=False)
    ids = [str(c["id"]) for c in cands[:5]]
    products = {str(r.id): _serialize_product(r) for r in product_service.sellable_by_ids(db, page.id, ids)}
    d = ai_decision.Decision(action="show_products", products=[i for i in ids if i in products], label="shopping")
    done = await executor.execute(db=db, page=page, session_row=session_row, psid=psid, page_id=page_id,
                                  access_token=access_token, decision=d, products=products, text=text,
                                  is_new_session=is_new_session)
    await _remember(db, page, psid, text, done.bot_turn)
    return Outcome(replied=True)


def _apply_brand_guard(db, page, text: str, decision) -> None:
    """A bare brand word ("ACI") lists every product of that brand, whatever the AI
    picked: the customer asked for the brand, not for the product they saw last."""
    word = query_match.brand_word(text)
    if not word or decision.action not in ("show_products", "product_detail", "ask_clarify", "cart_hint"):
        return
    if not query_match.is_brand_query(word, product_service.product_names_containing_any(db, page.id, [word])):
        return
    rows = product_service.sellable_starting_with(db, page.id, word)
    if len(rows) >= 2:
        tester_context.trace("ai_brand_guard", word=word, products=[r.product_name for r in rows])
        decision.action = "show_products"
        decision.products = [str(r.id) for r in rows]
        decision.hint = []


async def handle(*, db, page, session_row, psid: str, page_id: str, access_token: str, text: str) -> Outcome:
    session_info = intent.get_or_update_session(db, psid, page.id, "product_search")
    session_row = conversation_session_repo.get_for_psid(db, psid, page.id)
    verticals = query_analyzer.resolve_page_verticals(db, page.id)
    level = await asyncio.to_thread(behavior.level, page.id, psid)
    capped = await asyncio.to_thread(behavior.cap_reached, page.id)
    tester_context.trace("ai_level", level=level, budget_used_up=capped)

    if not await asyncio.to_thread(behavior.reply_allowed, page.id, psid, level):
        tester_context.trace("ai_rate_limited", note="abusive level: at most one reply per minute")
        return Outcome(replied=True)

    try:
        if level != "normal" or capped:
            light = await _light(page, session_row, text)
            if light is None:
                tester_context.trace("ai_fallback", reason="unusable light answer")
                return Outcome(replied=False)
            await asyncio.to_thread(behavior.record, page.id, psid, light["label"])
            tester_context.trace("ai_light", kind=light["kind"], label=light["label"])
            if light["kind"] != "shopping":
                return await _answer_light(db, page, session_row, psid, page_id, access_token, text, light, level,
                                           session_info["is_new_session"])
            if capped:
                return await _answer_degraded(db, page, session_row, psid, page_id, access_token, text,
                                              session_info["is_new_session"])

        candidates = await _candidates(db, page.id, text)
        tester_context.trace("ai_candidates", names=[c.get("product_name") for c in candidates])
        decision, allowed = await _decide(db, page, session_row, text, candidates, verticals, level=level)

        if decision is not None and decision.action == "search_again" and decision.search:
            s = decision.search
            more = await _candidates(
                db, page.id, s["query"], min_price=s["min_price"], max_price=s["max_price"],
                attributes=s["attributes"] or None, vertical_hint=s["vertical_hint"],
            )
            tester_context.trace("ai_search_again", query=s["query"], names=[c.get("product_name") for c in more])
            decision, allowed = await _decide(db, page, session_row, text, more, verticals, level=level, second_pass=True)
            if decision is not None and decision.action == "search_again":
                decision.action = "ask_clarify"
    except CircuitOpenError:
        tester_context.trace("ai_fallback", reason="CircuitOpenError")
        done = await _answer_degraded(db, page, session_row, psid, page_id, access_token, text,
                                      session_info["is_new_session"], only_if_found=True)
        if done.replied:
            llm_cost_tracker.set_path("ai:backoff:search")
            return done
        llm_cost_tracker.set_path("ai:backoff")
        await send_text_message(psid, msg.get("system.backoff"), page_id, access_token)
        return Outcome(replied=True)
    except Exception as exc:  # noqa: BLE001 — never lose the customer's message
        logger.warning("[AI] decision failed, using the fallback: %s", type(exc).__name__)
        tester_context.trace("ai_fallback", reason=type(exc).__name__)
        return await _answer_degraded(db, page, session_row, psid, page_id, access_token, text,
                                      session_info["is_new_session"], only_if_found=True)

    if decision is None:
        tester_context.trace("ai_fallback", reason="unusable answer")
        return await _answer_degraded(db, page, session_row, psid, page_id, access_token, text,
                                      session_info["is_new_session"], only_if_found=True)

    _apply_brand_guard(db, page, text, decision)
    new_level = await asyncio.to_thread(behavior.record, page.id, psid, decision.label)
    tester_context.trace(
        "ai_decision", action=decision.action, label=decision.label, language=decision.language,
        products=decision.products, hint=decision.hint, say=decision.say, level_after=new_level,
    )
    ids = list(dict.fromkeys(decision.products + [h["product"] for h in decision.hint]))
    products = {str(r.id): _serialize_product(r) for r in product_service.sellable_by_ids(db, page.id, ids)}

    free = level != "normal" and decision.label in _OFF_TOPIC_LABELS
    with free_replies() if free else _nullcontext():
        done = await executor.execute(
            db=db, page=page, session_row=session_row, psid=psid, page_id=page_id, access_token=access_token,
            decision=decision, products=products, text=text, is_new_session=session_info["is_new_session"],
        )
    if done.rewrite_text is not None:
        return Outcome(replied=False, rewrite_text=done.rewrite_text)

    await _remember(db, page, psid, text, done.bot_turn)
    return Outcome(replied=True)
