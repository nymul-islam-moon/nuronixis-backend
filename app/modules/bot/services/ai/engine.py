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
import re
import logging
from dataclasses import dataclass

from app.integrations import chat_memory, customer_behavior as behavior
from app.integrations.openai_client import CircuitOpenError, call_openai, get_client_with_timeout
from app.modules.bot.messages import msg
from app.modules.bot.repositories import conversation_session_repo
from app.modules.bot.services import intent, query_analyzer, query_match, tester_context
from app.modules.bot.services.ai import context as ai_context
from app.modules.bot.services.ai import decision as ai_decision
from app.modules.bot.services.ai import executor, handoff
from app.modules.bot.services.messenger.formatting import backorder_context
from app.modules.bot.services.messenger.replies import _serialize_product
from app.modules.bot.services.messenger.send import free_replies, send_text_message
from app.modules.catalog.services import product_service
from app.modules.customers.services import flag_service
from app.modules.catalog.services.search import cascade as search
from app.shared import llm_cost_tracker

logger = logging.getLogger(__name__)

MODEL = "gpt-4o-mini"
_OFF_TOPIC_LABELS = ("off_topic", "teasing")


@dataclass
class Outcome:
    replied: bool                       # the customer already got an answer
    rewrite_text: str | None = None     # continue through an existing command with this text


async def _candidates(db, page_id, query: str, limit: int | None = None, **filters) -> list[dict]:
    try:
        result = await search.search_products(db, page_id, query, limit=limit or ai_context.MAX_CANDIDATES,
                                              wide=True, **filters)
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
    if not tester_context.active():   # Test Lab spend has its own budget; it must not use up the page's cap
        await asyncio.to_thread(behavior.add_cost, page.id, behavior.cost_of(pt, ct))   # daily budget
    return raw


async def _decide(db, page, session_row, text, candidates, verticals, *, level="normal", second_pass=False):
    """(decision, allowed ids) — decision is None when the answer is unusable."""
    context, allowed = ai_context.build(db, page, session_row, text, candidates, backorder_context(), level)
    raw = await _ask(
        page, ai_decision.build_system_prompt(verticals, second_pass=second_pass), ai_decision.build_user_message(context),
    )
    pool = [*context["candidates"], *context["shown"], *[{"id": c["id"], "name": c["name"]} for c in context["cart"]]]
    names_by_id = {str(p["id"]): p.get("name") for p in pool if p.get("name")}
    decision = ai_decision.parse(raw, allowed, verticals, list(names_by_id.values()))
    if decision is not None and decision.action == "cart_hint":
        ai_decision.fix_size_qty(decision, text, names_by_id)
    return decision, allowed


async def _light(page, session_row, text) -> dict | None:
    turns = [{"who": t.get("role"), "text": t.get("text")} for t in (chat_memory.get_turns(page.id, session_row.psid)[-2:] if session_row else [])]
    raw = await _ask(page, ai_decision.build_light_prompt(),
                     json.dumps({"recent_turns": turns, "message": text}, ensure_ascii=False), max_tokens=120)
    return ai_decision.parse_light(raw)


async def _note_waste(db, page, psid, label) -> None:
    """The 5th pointless message in 3 days restricts the customer: the bot stops answering them."""
    n = await asyncio.to_thread(behavior.note_waste, page.id, psid, label)
    if n >= flag_service.WASTE_LIMIT:
        await asyncio.to_thread(flag_service.auto_restrict, db, page.id, psid)


_HANDS_OVER_ITSELF = ("contact_page", "complaint", "identity_probe")


async def _count_pair(db, page, psid, page_id, access_token, text, bad: bool) -> bool:
    """Count this customer message + bot reply. When the session has 5 bad pairs (or 3 in a row) the
    conversation goes to an expert instead of another bad answer; True means the customer was answered."""
    total, streak = await asyncio.to_thread(behavior.pair, page.id, psid, bad, text)
    tester_context.trace("ai_pair", bad=bad, bad_total=total, bad_in_a_row=streak)
    if not behavior.pairs_limit_reached(total, streak):
        return False
    await handoff.hand_over(db, page, psid, page_id, access_token, "bad_pairs", text)
    return True


async def _remember(db, page, psid, text, bot_turn) -> None:
    chat_memory.append_turns(page.id, psid, [("user", text), ("bot", bot_turn)])


async def _answer_light(db, page, session_row, psid, page_id, access_token, text, light, level, is_new_session) -> Outcome:
    """A non-shopping message in light mode: one short polite reply."""
    kind = light["kind"]
    d = ai_decision.Decision(action={"greeting": "greeting", "complaint": "complaint"}.get(kind, "small_talk"),
                             say="", label=light["label"], kind="chitchat" if kind != "small_talk" else "ack")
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


def _effective_price(p: dict) -> float:
    dp, pr = p.get("discount_price"), p.get("price")
    return float(dp if dp not in (None, 0) and (pr is None or float(dp) < float(pr)) else (pr or 0))


async def _apply_sort(db, page, decision, pool: list[dict]) -> None:
    """"cheapest / dearest": the code, not the AI, picks the products. It searches the kind of product the AI named
    (a wider list than the AI saw), keeps the kind the AI chose, and orders by the price the customer pays."""
    query = (decision.search or {}).get("query") or ""
    wide = await _candidates(db, page.id, query, limit=30) if query else []
    pool = wide or pool
    if not pool:
        return
    kinds = [str(p.get("category")) for p in pool if str(p.get("id")) in decision.products] or [str(pool[0].get("category"))]
    wanted = max(set(kinds), key=kinds.count)
    same = [p for p in pool if str(p.get("category")) == wanted] or pool
    same.sort(key=_effective_price, reverse=(decision.sort == "price_desc"))
    decision.products = [str(p["id"]) for p in same[:3]]
    tester_context.trace("ai_sorted", sort=decision.sort, category=wanted, products=[p.get("product_name") for p in same[:3]])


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
        decision.say = ""      # the list can hold several kinds of product: no AI header that names one


# A customer who names only a KIND of product ("rice", "chal ache?", "what kind of rice do you have?", "other
# varieties of dal") sees every product of that kind. The kind is the product name's last word ("Miniket Rice",
# "Mung Dal"), so "Rice Bran Oil" is oil, not rice.
_KIND_WORDS = {"chal": "rice", "চাল": "rice", "dal": "dal", "daal": "dal", "ডাল": "dal", "tel": "oil", "তেল": "oil",
               "chini": "sugar", "চিনি": "sugar", "lobon": "salt", "লবণ": "salt", "dim": "eggs", "ডিম": "eggs",
               "cha": "tea", "চা": "tea", "dudh": "milk", "দুধ": "milk", "ata": "flour", "atta": "flour",
               "আটা": "flour", "lentil": "dal", "lentils": "dal"}
_KIND_FILLER = frozenset({
    "what", "which", "kind", "kinds", "type", "types", "sort", "variety", "varieties", "other", "others", "more",
    "of", "do", "does", "you", "have", "has", "got", "any", "some", "is", "are", "there", "your", "the", "a", "an",
    "show", "me", "see", "want", "need", "i", "we", "please", "available", "in", "stock", "sell", "list", "all",
    "ache", "ase", "achhe", "ki", "kono", "konta", "kon", "dekhan", "dekhao", "lagbe", "chai", "amar", "r", "ar",
    "আছে", "কি", "কী", "কোন", "আর", "দেখান", "লাগবে", "চাই", "আমার", "কোনো",
})


# A meal or "something to eat" names no product: the code searches the typical products for it.
_MEALS = (
    (re.compile(r"breakfast|nasta|nashta|নাস্তা|সকালের", re.I), "eggs paratha bread butter tea milk honey"),
    (re.compile(r"\bsnacks?\b|tiffin|টিফিন", re.I), "chips chanachur noodles biscuit juice"),
    (re.compile(r"(anything|something|kichu|কিছু)\s+(to\s+)?(eat|khabar|khawar|খাবার|খাওয়ার)|\bfood\b|khabar|খাবার", re.I),
     "rice dal oil noodles snacks juice"),
)


def _meal_query(text: str) -> str | None:
    for pattern, query in _MEALS:
        if pattern.search(text or ""):
            return query
    return None


def _one_per_kind(pool: list[dict], n: int = 5) -> list[str]:
    seen, out = set(), []
    for p in pool:
        head = _head(p.get("product_name"))
        if head and head not in seen:
            seen.add(head)
            out.append(str(p["id"]))
        if len(out) == n:
            break
    return out


def _kind_word(text: str) -> str | None:
    words = [w for w in re.findall(r"[\w\u0980-\u09FF]+", (text or "").lower()) if w not in _KIND_FILLER]
    if len(words) != 1:
        return None
    return _KIND_WORDS.get(words[0], words[0])


def _head(name: str) -> str:
    base = re.sub(r"\s*\(.*?\)\s*$", "", name or "").strip().lower()
    return base.split()[-1] if base else ""


def _apply_kind_guard(text: str, decision, pool: list[dict]) -> None:
    """Every candidate of the kind the customer named, instead of the AI's subset (or its question)."""
    kind = _kind_word(text)
    if not kind or decision.action not in ("show_products", "ask_clarify") or decision.sort:
        return
    forms = {kind, kind + "s", kind.rstrip("s")}
    same = [str(p["id"]) for p in pool if _head(p.get("product_name")) in forms]
    if not same or same[:5] == decision.products[:5]:
        return
    tester_context.trace("ai_kind_guard", kind=kind, products=[p.get("product_name") for p in pool
                                                                 if str(p["id"]) in same][:5])
    if decision.action == "ask_clarify":
        decision.say = ""
    decision.action = "show_products"
    decision.products = same[:5]


_CART_WORD = re.compile(r"cart|কার্ট", re.IGNORECASE)
_CART_VIEW = re.compile(r"\bki\b|কি|কী|ache|আছে|dekh|দেখ|show|what|koto|কত|list|total", re.IGNORECASE)
_CART_CHANGE = re.compile(
    r"add|dao\b|dio\b|দাও|দিন|bad|remove|delete|clear|koro|kor\b|করো|যোগ|বাদ|lagbe|লাগবে|\d", re.IGNORECASE)


def _is_cart_view_question(text: str) -> bool:
    """"cart e ki ache", "amar cart dekhao": a question about the cart, never a change to it."""
    t = text or ""
    return bool(_CART_WORD.search(t) and _CART_VIEW.search(t) and not _CART_CHANGE.search(t))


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

    if _is_cart_view_question(text):
        # Reading the cart is a plain fact: show it directly, whatever the AI level or daily cap.
        tester_context.trace("ai_cart_view", note="cart question answered without the AI")
        await executor.execute(
            db=db, page=page, session_row=session_row, psid=psid, page_id=page_id, access_token=access_token,
            decision=ai_decision.Decision(action="show_cart", label="shopping"), products={}, text=text,
            is_new_session=session_info["is_new_session"],
        )
        return Outcome(replied=True)

    try:
        if level != "normal" or capped:
            light = await _light(page, session_row, text)
            if light is None:
                # The cheap classification gave nothing usable (a customer who writes abuse often gets this):
                # the fixed business message, never the error text.
                tester_context.trace("ai_fallback", reason="unusable light answer")
                light = {"kind": "off_topic", "say": "", "label": "off_topic"}
            await asyncio.to_thread(behavior.record, page.id, psid, light["label"])
            await _note_waste(db, page, psid, light["label"])
            tester_context.trace("ai_light", kind=light["kind"], label=light["label"])
            if light["kind"] != "shopping":
                return await _answer_light(db, page, session_row, psid, page_id, access_token, text, light, level,
                                           session_info["is_new_session"])
            if capped:
                return await _answer_degraded(db, page, session_row, psid, page_id, access_token, text,
                                              session_info["is_new_session"])

        candidates = await _candidates(db, page.id, text)
        sort_pool = candidates
        tester_context.trace("ai_candidates", names=[c.get("product_name") for c in candidates])
        decision, allowed = await _decide(db, page, session_row, text, candidates, verticals, level=level)
        second_pass_found = None

        if decision is not None and decision.search and decision.sort is None and (
                decision.action == "search_again" or (decision.action == "show_products" and not decision.products)):
            s = decision.search
            more = await _candidates(
                db, page.id, s["query"], min_price=s["min_price"], max_price=s["max_price"],
                attributes=s["attributes"] or None, vertical_hint=s["vertical_hint"],
            )
            tester_context.trace("ai_search_again", query=s["query"], names=[c.get("product_name") for c in more])
            sort_pool = more or candidates
            second_pass_found = more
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
        if await _count_pair(db, page, psid, page_id, access_token, text, bad=True):
            return Outcome(replied=True)
        return await _answer_degraded(db, page, session_row, psid, page_id, access_token, text,
                                      session_info["is_new_session"], only_if_found=True)

    if second_pass_found and decision is not None and decision.action in ("ask_clarify", "small_talk"):
        # The refined search found products but the AI gave only a sentence: keep its sentence and show them.
        tester_context.trace("ai_second_pass_products", names=[c.get("product_name") for c in second_pass_found[:3]])
        decision.action = "show_products"
        decision.products = [str(c["id"]) for c in second_pass_found[:3]]

    if decision is None:
        tester_context.trace("ai_fallback", reason="unusable answer")
        if await _count_pair(db, page, psid, page_id, access_token, text, bad=True):
            return Outcome(replied=True)
        return await _answer_degraded(db, page, session_row, psid, page_id, access_token, text,
                                      session_info["is_new_session"], only_if_found=True)

    _apply_brand_guard(db, page, text, decision)
    kind = _kind_word(text)
    if kind and decision.action in ("show_products", "ask_clarify") and not decision.sort \
            and not any(_head(p.get("product_name")) in (kind, kind + "s") for p in sort_pool):
        sort_pool = [*await _candidates(db, page.id, kind), *sort_pool]      # "chal" → search "rice"
    _apply_kind_guard(text, decision, list(sort_pool))
    meal = _meal_query(text)
    if meal and not decision.sort and (decision.action in ("ask_clarify", "catalog_overview")
                                       or (decision.action == "show_products" and not decision.products)):
        found = _one_per_kind(await _candidates(db, page.id, meal, limit=12))
        if found:
            tester_context.trace("ai_meal", query=meal, products=found)
            decision.action, decision.products, decision.say = "show_products", found, ""
    if decision.action == "show_products" and decision.sort:
        await _apply_sort(db, page, decision, list(sort_pool))
    new_level = await asyncio.to_thread(behavior.record, page.id, psid, decision.label)
    await _note_waste(db, page, psid, decision.label)
    if decision.label not in _OFF_TOPIC_LABELS and decision.action not in _HANDS_OVER_ITSELF:
        # Pointless chatter goes to the Restricted list; a conversation that is not going well goes to an expert.
        bad = (not decision.fit or decision.action == "ask_clarify"
               or (decision.action == "show_products" and not decision.products))
        if await _count_pair(db, page, psid, page_id, access_token, text, bad):
            return Outcome(replied=True)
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
