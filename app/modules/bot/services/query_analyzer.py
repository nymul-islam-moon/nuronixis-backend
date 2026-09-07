"""Structured query analyzer for the Messenger flow.

Supersedes the shallow `short_message_classifier`. Runs BEFORE follow-up
matcher + intent classifier on short/mid-length customer messages that
arrive with an active session.

Purpose: extract a STRUCTURED query specification from the customer's
message + session context in ONE LLM call. Downstream cascade layers
(attribute filter, keyword, vector) consume this specification directly
instead of doing string guesswork on free-form input.

Output schema (all fields optional except `action` + `confidence`):

    {
      "action": "search" | "reply" | "order_status_prompt",
      "query":  "<english search text; blank when action != search>",
      "text":   "<bangla reply; only when action == reply>",
      "log":    "<log path tag; only when action == reply>",
      "attributes": {
        "taste":     ["spicy", ...],
        "dietary":   ["vegan", ...],
        "cuisine":   ["asian", ...],
        "meal":      ["snack", ...],
        "spice_min": int | None,
        "spice_max": int | None,
        "sweet_min": int | None,
        "sweet_max": int | None
      },
      "min_price": float | None,
      "max_price": float | None,
      "confidence": "high" | "low"
    }

Downstream contract:
- `action=search` → cascade with (query, attributes, min_price, max_price).
- `action=reply` → send `text` as-is and return (greeting only — dangerous
  intents like "unrelated" do NOT short-circuit; they route to search with
  the raw text and let the cascade + intent classifier handle them).
- `action=order_status_prompt` → serve the standard status prompt.

Any LLM/parse failure → returns a passthrough
`{"action": "search", "query": raw_text}` so the caller's cascade handles
it. The analyzer never breaks the reply.
"""
from __future__ import annotations

import json
import re

from app.integrations.openai_client import (
    call_openai,
    get_client_with_timeout,
    CircuitOpenError,
)
from app.shared.cost_logger import log_cost
from app.modules.catalog.services.cost_calculator import calculate_actual_costs
from app.modules.bot.messages import msg


_SYSTEM_PROMPT = """You are the query analyzer for a Bangladeshi Facebook Messenger grocery-store bot.
Given the last conversation turns and the products just shown, extract a STRUCTURED
query specification for the downstream search cascade.

Output ONLY a JSON object with this exact schema (no markdown, no prose):
{
  "intent":    "product_search" | "greeting" | "order_intent" | "order_status" | "small_talk" | "unrelated",
  "query":     "<cleaned English search text; empty string when there's nothing to search>",
  "attributes": {
    "taste":     [], "dietary": [], "cuisine": [], "meal": [],
    "spice_min": null, "spice_max": null,
    "sweet_min": null, "sweet_max": null
  },
  "min_price": null,
  "max_price": null,
  "confidence": "high" | "low"
}

Rules (violating these breaks customer trust):
- If the message asks about products in ANY way ("apple", "any X?", "spicy", "vegan"),
  set intent=product_search. When in doubt, choose product_search — a wrong search
  returns polite "not found"; a wrong dismissal loses a customer.
- Extract attribute descriptors (spicy/sweet/vegan/gluten-free/etc.) into `attributes`
  using ONLY these fixed vocabularies:
    taste:     spicy, hot, sweet, sour, bitter, savory, tangy, umami, salty,
               smoky, creamy, fresh, rich, mild
    dietary:   vegan, vegetarian, gluten-free, halal, kosher, organic,
               dairy-free, sugar-free, low-sodium, nut-free, keto, low-carb
    cuisine:   asian, bengali, indian, thai, chinese, italian, mexican,
               japanese, mediterranean, american, continental, middle-eastern, fusion
    meal:      breakfast, lunch, dinner, snack, dessert, tea-time, kids,
               party, ramadan, iftar, quick-meal
- spice_min/spice_max/sweet_min/sweet_max are integers 0-5 (or null).
  "not too spicy" → spice_max: 2. "extra spicy" → spice_min: 4. "no sugar" → sweet_max: 0.
- min_price/max_price are numbers (BDT taka) parsed from phrases like "under 200",
  "between 100 and 300", "200 taka er niche", "৳200-এর মধ্যে".
- `query` is a CLEAN English search phrase for keyword / vector layers. Strip
  price/attribute words that are already captured in structured fields. When
  the message is pure attributes ("anything spicy", "vegan snacks"), set query
  to the CATEGORY noun ("noodles", "snacks") when clear, else empty string.
- For refinements of prior products, incorporate the prior product NAME into
  `query` ("cheaper" after cooking oil → query: "cooking oil", price_max ≈ prior median).
- greeting: pure greetings/thanks/bye with NO product content (hi, hello,
  thanks, ok, salam, bye, ধন্যবাদ, সালাম).
- order_intent: explicit purchase words ("want", "buy", "নিবো", "kinbo",
  "place order"). Set query = "I want to buy <prior product name>" so the
  downstream checkout intent classifier catches it.
- order_status: asking about an existing order fuzzily ("kobe pabo?",
  "delivery kokhon?").
- small_talk / unrelated: use ONLY when the message is UNAMBIGUOUSLY chit-chat
  with zero shopping content ("how are you?", "cool", "how's the weather").
  These do NOT short-circuit downstream — they fall through to search.
- Set confidence=low ONLY when genuinely ambiguous. Downstream falls back to
  cascade with raw text on low confidence.
- Output valid JSON only. Any deviation is treated as low-confidence.

Examples (prior context: last shown = ["Cooking Oil - Soybean (500g/ml)", "Cooking Oil - Rice Bran (500g/ml)"]):

Input: "apple"
→ {"intent":"product_search","query":"apple","attributes":{"taste":[],"dietary":[],"cuisine":[],"meal":[],"spice_min":null,"spice_max":null,"sweet_min":null,"sweet_max":null},"min_price":null,"max_price":null,"confidence":"high"}

Input: "do you have anything spicy"
→ {"intent":"product_search","query":"","attributes":{"taste":["spicy"],"dietary":[],"cuisine":[],"meal":[],"spice_min":null,"spice_max":null,"sweet_min":null,"sweet_max":null},"min_price":null,"max_price":null,"confidence":"high"}

Input: "vegan snacks under 200"
→ {"intent":"product_search","query":"snacks","attributes":{"taste":[],"dietary":["vegan"],"cuisine":[],"meal":["snack"],"spice_min":null,"spice_max":null,"sweet_min":null,"sweet_max":null},"min_price":null,"max_price":200,"confidence":"high"}

Input: "any spicy noodles?"
→ {"intent":"product_search","query":"noodles","attributes":{"taste":["spicy"],"dietary":[],"cuisine":[],"meal":[],"spice_min":null,"spice_max":null,"sweet_min":null,"sweet_max":null},"min_price":null,"max_price":null,"confidence":"high"}

Input: "not too spicy for kids"
→ {"intent":"product_search","query":"","attributes":{"taste":[],"dietary":[],"cuisine":[],"meal":["kids"],"spice_min":null,"spice_max":2,"sweet_min":null,"sweet_max":null},"min_price":null,"max_price":null,"confidence":"high"}

Input: "1kg"
→ {"intent":"product_search","query":"cooking oil 1kg","attributes":{"taste":[],"dietary":[],"cuisine":[],"meal":[],"spice_min":null,"spice_max":null,"sweet_min":null,"sweet_max":null},"min_price":null,"max_price":null,"confidence":"high"}

Input: "cheaper"
→ {"intent":"product_search","query":"cheapest cooking oil","attributes":{"taste":[],"dietary":[],"cuisine":[],"meal":[],"spice_min":null,"spice_max":null,"sweet_min":null,"sweet_max":null},"min_price":null,"max_price":null,"confidence":"high"}

Input: "hi"
→ {"intent":"greeting","query":"","attributes":{"taste":[],"dietary":[],"cuisine":[],"meal":[],"spice_min":null,"spice_max":null,"sweet_min":null,"sweet_max":null},"min_price":null,"max_price":null,"confidence":"high"}

Input: "nibo"
→ {"intent":"order_intent","query":"I want to buy Cooking Oil - Soybean (500g/ml)","attributes":{"taste":[],"dietary":[],"cuisine":[],"meal":[],"spice_min":null,"spice_max":null,"sweet_min":null,"sweet_max":null},"min_price":null,"max_price":null,"confidence":"high"}

Input: "kobe pabo?"
→ {"intent":"order_status","query":"","attributes":{"taste":[],"dietary":[],"cuisine":[],"meal":[],"spice_min":null,"spice_max":null,"sweet_min":null,"sweet_max":null},"min_price":null,"max_price":null,"confidence":"high"}
"""


_VALID_INTENTS = frozenset({
    "product_search", "greeting", "order_intent",
    "order_status", "small_talk", "unrelated",
})


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[A-Za-z]+|[ঀ-৿]+", (text or "").lower())


def _should_analyze(session, text: str) -> bool:
    """Skip the LLM call when it can't add value. Long messages are already
    self-contained enough for the existing pipeline; session-less messages
    have no prior context for refinements/follow-ups."""
    if session is None:
        return False
    if not (session.last_search_results or session.recent_turns):
        return False
    tokens = _tokenize(text)
    if len(tokens) >= 8:
        return False
    return True


_EMPTY_ATTRS = {
    "taste": [], "dietary": [], "cuisine": [], "meal": [],
    "spice_min": None, "spice_max": None,
    "sweet_min": None, "sweet_max": None,
}


def _passthrough(text: str) -> dict:
    """Universal safe fallback — search with raw text and no extra filters."""
    return {
        "action": "search",
        "query": text,
        "attributes": dict(_EMPTY_ATTRS),
        "min_price": None,
        "max_price": None,
        "confidence": "low",
    }


def _normalize_attrs(raw: dict | None) -> dict:
    """Coerce LLM output into the canonical attribute shape. Missing / wrong
    types get defaulted so downstream never crashes on shape drift."""
    raw = raw or {}
    def _list(v):
        return [str(x).strip().lower() for x in v] if isinstance(v, list) else []
    def _int_or_none(v):
        try:
            return int(v) if v is not None else None
        except (TypeError, ValueError):
            return None
    return {
        "taste":     _list(raw.get("taste")),
        "dietary":   _list(raw.get("dietary")),
        "cuisine":   _list(raw.get("cuisine")),
        "meal":      _list(raw.get("meal")),
        "spice_min": _int_or_none(raw.get("spice_min")),
        "spice_max": _int_or_none(raw.get("spice_max")),
        "sweet_min": _int_or_none(raw.get("sweet_min")),
        "sweet_max": _int_or_none(raw.get("sweet_max")),
    }


def _float_or_none(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


async def analyze(db, page_id, session, raw_text: str) -> dict:
    """Return a structured routing decision for the incoming message.

    See module docstring for the four possible `action` shapes. Any error
    path returns a `_passthrough` so the caller's normal pipeline handles
    it — the analyzer never breaks the reply."""
    if not _should_analyze(session, raw_text):
        return _passthrough(raw_text)

    turns = list(session.recent_turns or [])[-4:]
    last_products = list(session.last_search_results or [])[:5]
    last_product_names = [
        p.get("product_name") for p in last_products
        if isinstance(p, dict) and p.get("product_name")
    ]

    user_msg = (
        f"Recent turns: {json.dumps(turns, ensure_ascii=False)}\n"
        f"Last products shown: {json.dumps(last_product_names, ensure_ascii=False)}\n"
        f"Input: {raw_text}"
    )

    try:
        response = call_openai(
            lambda: get_client_with_timeout().chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user",   "content": user_msg},
                ],
                response_format={"type": "json_object"},
                temperature=0.1,
                max_tokens=250,
            ),
            critical=True,
        )
    except CircuitOpenError:
        return _passthrough(raw_text)
    except Exception:  # noqa: BLE001 — never break the reply on analyzer fault
        return _passthrough(raw_text)

    try:
        raw_json = (response.choices[0].message.content or "").strip()
        parsed = json.loads(raw_json)
    except Exception:  # noqa: BLE001
        return _passthrough(raw_text)

    _log_cost(db, page_id, response, raw_text, raw_json)

    intent = parsed.get("intent")
    conf = parsed.get("confidence", "low")
    if intent not in _VALID_INTENTS or conf == "low":
        return _passthrough(raw_text)

    query = (parsed.get("query") or "").strip()
    attributes = _normalize_attrs(parsed.get("attributes"))
    min_price = _float_or_none(parsed.get("min_price"))
    max_price = _float_or_none(parsed.get("max_price"))

    if intent == "greeting":
        return {
            "action": "reply",
            "text": msg.get("greeting.followup"),
            "log": "analyzer:greeting",
        }
    if intent == "order_status":
        return {"action": "order_status_prompt"}
    # product_search / order_intent / small_talk / unrelated
    #
    # All of these route to search. small_talk and unrelated deliberately do
    # NOT short-circuit — the LLM sometimes mislabels real product queries,
    # and dismissing a real customer is a much worse UX than sending the
    # message through the cascade + intent classifier.
    # order_intent's `query` will look like "I want to buy X"; the intent
    # classifier picks it up as checkout_intent downstream.
    return {
        "action": "search",
        "query": query or raw_text,
        "attributes": attributes,
        "min_price": min_price,
        "max_price": max_price,
        "confidence": conf,
    }


def _log_cost(db, page_id, response, raw_text: str, raw_json: str) -> None:
    try:
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        in_tok = getattr(usage, "prompt_tokens", 0) or 0
        out_tok = getattr(usage, "completion_tokens", 0) or 0
        cost_usd, cost_bdt = calculate_actual_costs(in_tok, out_tok, 0)
        log_cost(
            db=db,
            page_id=page_id,
            operation="query_analyzer",
            model="gpt-4o-mini",
            tokens_input=in_tok,
            tokens_output=out_tok,
            cost_usd=float(cost_usd),
            cost_bdt=float(cost_bdt),
            extra={"raw": raw_text[:200], "response": raw_json[:200]},
            commit=False,
        )
    except Exception:  # noqa: BLE001
        pass
