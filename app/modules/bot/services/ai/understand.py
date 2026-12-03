"""Question understanding: map a customer's message onto THIS shop's catalog.

One small AI call (gpt-4o-mini) reads the message, the last turns and the Page's own taxonomy (its kinds, groups
and brands, read from its products) and answers with a structured request. Nothing here knows any product,
brand or shop: whatever the customer writes, in any language or spelling, is mapped by the AI onto whatever
this Page sells. Cached per Page (the cache is dropped whenever the Page's products change).

Request types:
    product   a specific product (a name, or a brand + kind)
    kind      a kind of product
    group     a big family of products
    eat       something to eat now
    drink     something to drink
    meal      a meal or snack time
    brand     only a brand
    browse    what does the shop sell
    cart      what is in my cart
    followup  refers to earlier products or an order, or adds / removes something
    other     greetings, thanks, chit-chat, complaints, anything else
Every request also carries "search": the product words in English, for the product search.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re

from app.integrations.openai_client import call_openai, get_client_with_timeout
from app.modules.catalog.services import catalog_taxonomy
from app.modules.catalog.services.search import search_cache
from app.shared import llm_cost_tracker

logger = logging.getLogger(__name__)

MODEL = "gpt-4o-mini"
TIMEOUT_S = 8.0
TYPES = ("product", "kind", "group", "eat", "drink", "meal", "brand", "browse", "cart", "followup", "other")
MEALS = ("breakfast", "lunch", "dinner", "snack")
RECIPE_TYPES = frozenset({"product", "kind", "group", "eat", "drink", "meal", "brand", "browse"})
_CACHE_PREFIX = "understand:v6:"

_SYSTEM = """You read one message a customer sent to an online shop on Messenger (English, Bangla or Banglish)
and map it onto THIS shop's catalog. Answer with JSON only:
{"type": one of %(types)s,
 "kinds": [kinds from the shop's list that answer the message, exactly as spelled there],
 "group": a group from the shop's list or null,
 "meal": one of %(meals)s or null,
 "brand": a brand from the shop's list or null,
 "product": the product words the customer wrote (for type product), else null,
 "search": the product the customer is looking for, in short English words without question words or
           greetings (a kind, a name, a brand, a size), or null when they look for no product,
 "max_price": number or null, "min_price": number or null,
 "sort": "price_asc" | "price_desc" | null}
Rules:
- product: the customer names one specific product (a product name, or brand + kind): put their words in
  "product" and its kind in "kinds" when the shop has that kind.
- kind: they ask for a kind of product, in any language or spelling (each kind's "also_called" lists its
  Bangla and Banglish names; translate other spellings yourself): list every kind of the shop that is that kind, including narrower kinds whose parent it is.
- group: they ask for a big family of products: "group" = the shop's group, and "kinds" = the shop's kinds in it.
- eat: they want food to eat, in any words: "kinds" = the shop's ready-to-eat kinds. drink: something to drink.
- meal: a meal or snack time is named, in any language.
- brand: only a brand is named.
- product: ONLY a specific product name or brand. A description of a kind ("cooking oil", "toilet cleaner",
  "something sweet") is kind, never product.
- browse: ONLY a general question about what the shop sells. Asking whether there is something to eat or
  drink, a kind or a group is
  never browse.
- cart: they ask what is in their cart (not adding or removing anything).
- followup: the message refers to products already shown or an order, asks the price of "this one", or adds,
  removes or changes something in the cart.
- other: greetings, thanks, chit-chat, complaints, questions about the shop, anything else.
- Asking for cheap ones -> sort price_asc; the best or most expensive -> price_desc; a price limit in any
  words -> max_price / min_price.
- Copy each kind exactly as its "kind" value in the shop's list, most fitting first. Use only kinds, groups
  and brands that appear in the shop's lists; never invent one. A kind the shop does not
  sell gives an empty "kinds" list.
Examples of the difference (any language works the same way):
- "anything to eat?" / "kichu khabar ache?" -> eat;   "anything to drink?" -> drink
- "what do you sell?" / "ki ki pawa jay?" -> browse
- "do you have <a kind>?" -> kind;   "<a brand>" -> brand;   "<a kind> under 30 taka" -> kind with max_price"""


def _shop_block(tax: dict, main_products: str | None) -> str:
    kinds = [{"kind": k["kind"], "also_called": [n for n in (k.get("kind_bn"), k.get("kind_banglish")) if n],
              "parent": k["parent_kind"], "group": k["group"], "food": k["food_state"]}
             for k in tax.get("kinds", [])[:120]]
    return json.dumps({"shop_sells": main_products or None, "kinds": kinds,
                       "groups": tax.get("groups", [])[:40], "brands": tax.get("brands", [])[:60]},
                      ensure_ascii=False)


def _clean(raw: str, tax: dict) -> dict | None:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("type") not in TYPES:
        return None
    known_kinds = {k["kind"] for k in tax.get("kinds", [])}
    known_groups = set(tax.get("groups", []))
    known_brands = {b.lower(): b for b in tax.get("brands", [])}
    asked = [k.get("kind") if isinstance(k, dict) else k for k in (data.get("kinds") or [])]
    names = [re.sub(r"\s*\(.*$", "", str(k or "")).strip().lower() for k in asked]     # "rice (grain, food)" -> rice
    kinds = [k for k in names if k in known_kinds]
    group = str(data.get("group") or "").strip().lower() or None
    brand = known_brands.get(str(data.get("brand") or "").strip().lower())

    def num(v):
        try:
            return float(v) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None

    request = {
        "type": data["type"],
        "kinds": list(dict.fromkeys(kinds)),
        "group": group if group in known_groups else None,
        "meal": data.get("meal") if data.get("meal") in MEALS else None,
        "brand": brand,
        "product": (str(data.get("product") or "").strip() or None),
        "search": (str(data.get("search") or "").strip()[:120] or None),
        "max_price": num(data.get("max_price")),
        "min_price": num(data.get("min_price")),
        "sort": data.get("sort") if data.get("sort") in ("price_asc", "price_desc") else None,
    }
    if request["type"] in ("browse", "group") and request["group"] and not request["kinds"]:
        request["type"] = _browse_with_group(request["group"], tax)   # "kichu khabar" -> food family -> eat
    elif request["type"] == "browse" and request["search"]:
        request["type"] = "other"          # "shampoo ache?": a product word, not "what do you sell"
    if request["type"] == "product" and not request["product"]:
        request["type"] = "kind"           # "soft drink under 30 taka": a kind with a price limit
    return request


def _browse_with_group(group: str, tax: dict) -> str:
    """The AI said "what do you sell" but named a family: the customer asked for that family. A family of food
    with ready-to-eat kinds is a request for something to eat; a family of drinks for something to drink."""
    states = {k.get("food_state") for k in tax.get("kinds", []) if k.get("group") == group}
    if states and states <= {"ready_to_eat", "needs_cooking", "ingredient"} and "ready_to_eat" in states:
        return "eat"
    if states == {"drink"}:
        return "drink"
    return "group"


def _call(system: str, user: str) -> tuple[str, int, int]:
    response = call_openai(
        lambda: get_client_with_timeout(TIMEOUT_S, 1).chat.completions.create(
            model=MODEL, temperature=0, max_tokens=320, response_format={"type": "json_object"},
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        ),
        critical=True,
    )
    usage = getattr(response, "usage", None)
    pt = getattr(usage, "prompt_tokens", 0) or 0
    ct = getattr(usage, "completion_tokens", 0) or 0
    llm_cost_tracker.record_llm(MODEL, pt, ct)
    return response.choices[0].message.content or "", pt, ct


def _key(text: str) -> str:
    return _CACHE_PREFIX + re.sub(r"\s+", " ", (text or "").strip().lower())[:300]


async def understand(db, page, text: str, recent_turns: list[dict] | None = None,
                     main_products: str | None = None) -> tuple[dict | None, tuple[int, int]]:
    """(request, (prompt tokens, completion tokens)). request is None when the shop has no profiled products
    yet or the AI answer is unusable — the caller then uses its earlier flow."""
    tax = catalog_taxonomy.taxonomy(db, page.id)
    if not tax.get("kinds"):
        return None, (0, 0)
    key = _key(text)
    try:                                   # only answers that do not depend on the conversation are cached
        hit = search_cache.get(str(page.id), key)
    except Exception:  # noqa: BLE001
        hit = None
    if hit is not None:
        return hit, (0, 0)
    system = _SYSTEM % {"types": json.dumps(list(TYPES)), "meals": json.dumps(list(MEALS))}
    user = json.dumps({"shop": json.loads(_shop_block(tax, main_products)),
                       "recent_turns": (recent_turns or [])[-2:], "message": text}, ensure_ascii=False)
    try:
        raw, pt, ct = await asyncio.to_thread(_call, system, user)
    except Exception as exc:  # noqa: BLE001 — understanding is a help, never a blocker
        logger.warning("[UNDERSTAND] failed: %s", type(exc).__name__)
        return None, (0, 0)
    request = _clean(raw, tax)
    if request is not None and request["type"] != "followup":
        try:
            search_cache.set(str(page.id), key, request)
        except Exception:  # noqa: BLE001
            pass
    return request, (pt, ct)
