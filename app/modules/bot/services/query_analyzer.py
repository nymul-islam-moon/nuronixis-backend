"""Structured query analyzer for the Messenger flow.

Vertical-aware: reads the page's BusinessProfile.business_types, loads the
union of attribute schemas for those verticals from the SchemaRegistry, and
asks the LLM to extract a structured query specification using ONLY the
attribute keys and vocabularies that make sense for this page's verticals.

Runs BEFORE follow-up matcher + intent classifier on short/mid-length
messages when the session has prior context.

Output shape (all optional except `action`):

    {
      "action":        "search" | "reply" | "order_status_prompt",   (reply: greeting or small talk)
      "query":         "<english search text; blank when nothing to search>",
      "text":          "<bangla reply; only when action == reply>",
      "log":           "<log path tag; only when action == reply>",
      "vertical_hint": "<one of the page's business_types, or None>",
      "attributes":    { ...schema-typed keys picked from the vertical vocab... },
      "min_price":     float | None,
      "max_price":     float | None,
      "confidence":    "high" | "low"
    }

Contract with the search cascade:
- `attributes` is a generic dict; the schema registry drives which SQL operator
  the repo uses per key. New verticals plug in by editing the JSON schema
  registry only — no analyzer or repo code change needed.
- `vertical_hint` is a SOFT signal — search may boost same-vertical products
  in ranking but must not hard-exclude cross-vertical matches (mixed stores).

Failure policy: any LLM/JSON error → passthrough `{"action": "search",
"query": raw_text}`. The analyzer never breaks the reply.
"""
from __future__ import annotations

import json
import re

from app.integrations.openai_client import (
    call_openai,
    get_client_with_timeout,
    CircuitOpenError,
)
from app.modules.catalog.services.attribute_schemas import schemas as _schemas
from app.modules.bot.messages import msg
from app import models


_VALID_INTENTS = frozenset({
    "product_search", "greeting", "order_intent",
    "order_status", "small_talk", "unrelated",
})


# Sensitive-vertical safety layers applied to the analyzer prompt when the
# page sells one of these verticals. Same list the enrichment prompt uses.
_SENSITIVE_ANALYZER_RULES = {
    "health_medicine": (
        "- HEALTH/MEDICINE: extract symptom_category, form, prescription, age_group. "
        "Never interpret the customer's symptoms into a diagnosis or dosage."
    ),
    "adult_products": (
        "- ADULT PRODUCTS: use clinical terminology only in the rewritten query. "
        "Do NOT expand or embellish descriptive language."
    ),
}


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[A-Za-z]+|[ঀ-৿]+", (text or "").lower())


def _should_analyze(session, text: str) -> bool:
    if session is None:
        return False
    if not (session.last_search_results or session.recent_turns):
        return False
    tokens = _tokenize(text)
    if len(tokens) >= 8:
        return False
    return True


def _resolve_page_verticals(db, page_id) -> list[str]:
    """Return the page's business_types, filtered to schema-known keys.
    Defaults to ['general_mixed'] when the page has none set or unknown types.
    Mirrors _resolve_page_verticals in product_upload_enrichment."""
    known = set(_schemas.known_verticals())
    page = db.query(models.Page).filter(models.Page.id == page_id).first()
    if page is None or page.business_profile is None:
        return ["general_mixed"]
    raw = page.business_profile.business_types or []
    filtered = [v for v in raw if v in known]
    return filtered or ["general_mixed"]


def attribute_prompt_sections(verticals: list[str]) -> tuple[str, str]:
    """(attribute schema text, sensitive-vertical rules text) for a prompt — shared
    by the classic analyzer and the AI decision so both use the same vocabulary."""
    schema_blocks = [f"### vertical: {v}\n{_schemas.describe_for_prompt(v)}" for v in verticals]
    safety_lines = [_SENSITIVE_ANALYZER_RULES[v] for v in _schemas.sensitive_hits(verticals)]
    safety = "\nSensitive-vertical rules:\n" + "\n".join(safety_lines) if safety_lines else ""
    return "\n".join(schema_blocks), safety


def resolve_page_verticals(db, page_id) -> list[str]:
    return _resolve_page_verticals(db, page_id)


def normalize_attrs(raw, allowed_vertical: str | None) -> dict:
    return _normalize_attrs(raw, allowed_vertical)


def passthrough(raw_text: str) -> dict:
    """The no-analysis result: search the customer's words as typed."""
    return _passthrough(raw_text)


def _build_system_prompt(verticals: list[str]) -> str:
    """Assemble the vertical-aware system prompt at request time. Includes each
    of the page's business_types' schemas so the LLM knows which attribute keys
    and vocabularies are legal for this page."""
    schema_blocks: list[str] = []
    for v in verticals:
        schema_blocks.append(
            f"### vertical: {v}\n"
            f"{_schemas.describe_for_prompt(v)}"
        )

    safety_lines = [_SENSITIVE_ANALYZER_RULES[v] for v in _schemas.sensitive_hits(verticals)]
    safety_section = "\nSensitive-vertical rules:\n" + "\n".join(safety_lines) if safety_lines else ""

    multi_vertical_note = (
        f"This page sells multiple verticals: {json.dumps(verticals)}. "
        f"When the customer's query is vertical-specific, set `vertical_hint` to the "
        f"matching business_type and extract attributes ONLY from that vertical's schema. "
        f"When the query is cross-vertical or generic, leave `vertical_hint` null."
        if len(verticals) > 1
        else f'This page sells only "{verticals[0]}". Set vertical_hint to "{verticals[0]}" when a product query. Use only that schema for attributes.'
    )

    return f"""You are the query analyzer for a Bangladeshi Facebook Messenger e-commerce bot.
Given the last conversation turns and the products just shown, extract a STRUCTURED
query specification for the downstream search cascade.

{multi_vertical_note}

Output ONLY a JSON object with this exact schema (no markdown, no prose):
{{
  "intent":        "product_search" | "greeting" | "order_intent" | "order_status" | "small_talk" | "unrelated",
  "query":         "<cleaned English search text; empty string when nothing to search>",
  "vertical_hint": "<one of the page's business_types listed above, or null>",
  "attributes":    {{ ...only keys defined in the chosen vertical's schema below, values from its vocab... }},
  "min_price":     null,
  "max_price":     null,
  "confidence":    "high" | "low"
}}

Attribute schemas available for this page:
{chr(10).join(schema_blocks)}
{safety_section}

Rules (violating these breaks customer trust):
- If the message asks about products in ANY way (a name, a descriptor, a full
  question), set intent=product_search. When in doubt, choose product_search —
  a wrong search returns polite "not found"; a wrong dismissal loses a customer.
- Attribute values MUST come from the fixed vocabularies for the chosen vertical.
  Making up new tokens breaks downstream deterministic filtering.
- Range attributes (spice_level, sweetness_level, spf, etc.) expose _min/_max
  keys (e.g., "not too spicy" → spice_level_max: 2; "extra spicy" → spice_level_min: 4).
- min_price / max_price are BDT taka numbers parsed from "under 200", "৳200-এর মধ্যে",
  "200 tk er niche", "between 100 and 300".
- `query` is CLEAN English search text for keyword / vector layers. Strip
  price/attribute words already captured in structured fields. When the query
  is purely attribute-based ("anything spicy", "vegan snacks"), set query to
  the category noun ("noodles", "snacks") if clear, else empty string.
- Prior products: put a previously shown product into `query` ONLY when the
  message clearly refers to it ("eta koto?", "this one in red", "ar ache?",
  "size ki?"). Never copy a prior product into `query` for a message that does
  not ask about products.
- greeting: pure greetings with NO product content (hi, hello, thanks, ok, salam, bye).
- order_intent: explicit purchase words. Set query = "I want to buy <prior product>".
- order_status: fuzzy status question ("kobe pabo?", "delivery kokhon?").
- small_talk / unrelated: chit-chat with zero shopping content — a person's name,
  "ok bye", "don't disturb me", "leave me", "who are you to me", jokes. Set
  query to "". The customer gets a short polite reply; nothing is searched.
- Confidence "low" ONLY for genuinely ambiguous messages. Downstream falls
  back to raw-text search on low confidence.
- Output valid JSON only. Any deviation is treated as low-confidence.

Examples (illustrative — actual vocab depends on this page's schemas):

If the page sells [grocery]:
  "do you have anything spicy" → {{"intent":"product_search","query":"","vertical_hint":"grocery","attributes":{{"taste":["spicy"]}},"min_price":null,"max_price":null,"confidence":"high"}}
  "vegan snacks under 200"     → {{"intent":"product_search","query":"snacks","vertical_hint":"grocery","attributes":{{"dietary":["vegan"],"meal":["snack"]}},"min_price":null,"max_price":200,"confidence":"high"}}
  "not too spicy for kids"     → {{"intent":"product_search","query":"","vertical_hint":"grocery","attributes":{{"meal":["kids"],"spice_level_max":2}},"min_price":null,"max_price":null,"confidence":"high"}}

If the page sells [electronics]:
  "any gaming laptops?"        → {{"intent":"product_search","query":"laptop","vertical_hint":"electronics","attributes":{{"device_type":["laptop"],"use_case":["gaming"]}},"min_price":null,"max_price":null,"confidence":"high"}}
  "wireless mouse"             → {{"intent":"product_search","query":"mouse","vertical_hint":"electronics","attributes":{{"device_type":["mouse"],"connectivity":["wireless"]}},"min_price":null,"max_price":null,"confidence":"high"}}

If the page sells [health_medicine]:
  "something for fever"        → {{"intent":"product_search","query":"","vertical_hint":"health_medicine","attributes":{{"symptom_category":["fever"]}},"min_price":null,"max_price":null,"confidence":"high"}}

If the page sells [clothing_fashion]:
  "red saree size m"           → {{"intent":"product_search","query":"saree","vertical_hint":"clothing_fashion","attributes":{{"garment_type":["saree"],"color":["red"],"size":["m"]}},"min_price":null,"max_price":null,"confidence":"high"}}

Universal (independent of vertical):
  "hi"           → {{"intent":"greeting","query":"","vertical_hint":null,"attributes":{{}},"min_price":null,"max_price":null,"confidence":"high"}}
  "dont disturb me" → {{"intent":"small_talk","query":"","vertical_hint":null,"attributes":{{}},"min_price":null,"max_price":null,"confidence":"high"}}
  "Rahim Uddin"  → {{"intent":"unrelated","query":"","vertical_hint":null,"attributes":{{}},"min_price":null,"max_price":null,"confidence":"high"}}
  "eta koto?" (after showing "Basmati Rice 5kg") → {{"intent":"product_search","query":"Basmati Rice 5kg","vertical_hint":null,"attributes":{{}},"min_price":null,"max_price":null,"confidence":"high"}}
  "kobe pabo?"   → {{"intent":"order_status","query":"","vertical_hint":null,"attributes":{{}},"min_price":null,"max_price":null,"confidence":"high"}}
  "apple"        → {{"intent":"product_search","query":"apple","vertical_hint":null,"attributes":{{}},"min_price":null,"max_price":null,"confidence":"high"}}
"""


def _empty_attrs() -> dict:
    return {}


def _passthrough(text: str) -> dict:
    return {
        "action":        "search",
        "query":         text,
        "vertical_hint": None,
        "attributes":    _empty_attrs(),
        "min_price":     None,
        "max_price":     None,
        "confidence":    "low",
    }


def _float_or_none(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _normalize_attrs(raw, allowed_vertical: str | None) -> dict:
    """Coerce LLM output into a clean dict — string leaves, list leaves, int
    leaves are all kept as-is (the repo's schema-driven filter engine decides
    per-key how to apply them). Empty and null leaves are dropped."""
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for k, v in raw.items():
        if v is None or v == "" or v == []:
            continue
        if isinstance(v, list):
            cleaned = [str(x).strip().lower() for x in v if x not in (None, "")]
            if cleaned:
                out[str(k)] = cleaned
        elif isinstance(v, bool):
            out[str(k)] = v
        elif isinstance(v, (int, float)):
            out[str(k)] = v
        elif isinstance(v, str):
            out[str(k)] = v.strip().lower()
    return out


async def analyze(db, page_id, session, raw_text: str) -> dict:
    """Return a structured routing decision for the incoming message.

    Any LLM/parse/circuit failure returns a passthrough — the caller's normal
    pipeline handles the raw text. Analyzer never breaks the reply."""
    if not _should_analyze(session, raw_text):
        return _passthrough(raw_text)

    verticals = _resolve_page_verticals(db, page_id)
    turns = list(session.recent_turns or [])[-4:]
    last_products = list(session.last_search_results or [])[:5]
    last_product_names = [
        p.get("product_name") for p in last_products
        if isinstance(p, dict) and p.get("product_name")
    ]

    system_prompt = _build_system_prompt(verticals)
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
                    {"role": "system", "content": system_prompt},
                    {"role": "user",   "content": user_msg},
                ],
                response_format={"type": "json_object"},
                temperature=0.1,
                max_tokens=350,
            ),
            critical=True,
        )
    except CircuitOpenError:
        return _passthrough(raw_text)
    except Exception:  # noqa: BLE001
        return _passthrough(raw_text)

    try:
        raw_json = (response.choices[0].message.content or "").strip()
        parsed = json.loads(raw_json)
    except Exception:  # noqa: BLE001
        return _passthrough(raw_text)

    intent = parsed.get("intent")
    conf = parsed.get("confidence", "low")
    if intent not in _VALID_INTENTS or conf == "low":
        return _passthrough(raw_text)

    query = (parsed.get("query") or "").strip()
    vertical_hint = (parsed.get("vertical_hint") or "").strip().lower() or None
    if vertical_hint is not None and vertical_hint not in verticals:
        # LLM invented a vertical the page doesn't sell — drop the hint but
        # keep the rest of the analysis. Cascade will use whichever match layer
        # wins on raw text.
        vertical_hint = None
    attributes = _normalize_attrs(parsed.get("attributes"), vertical_hint)
    min_price = _float_or_none(parsed.get("min_price"))
    max_price = _float_or_none(parsed.get("max_price"))

    if intent == "greeting":
        return {
            "action": "reply",
            "text":   msg.get("greeting.followup"),
            "log":    "analyzer:greeting",
        }
    if intent == "order_status":
        return {"action": "order_status_prompt"}
    if intent in ("small_talk", "unrelated"):
        # Confident chit-chat: a polite reply, never a search. Searching here
        # used to answer "dont disturb me" with the product shown before it.
        return {
            "action": "reply",
            "text":   msg.get("greeting.small_talk"),
            "log":    f"analyzer:{intent}",
        }

    # product_search / order_intent route to search.
    return {
        "action":        "search",
        "query":         query or raw_text,
        "vertical_hint": vertical_hint,
        "attributes":    attributes,
        "min_price":     min_price,
        "max_price":     max_price,
        "confidence":    conf,
    }


