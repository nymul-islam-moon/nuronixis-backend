"""Short-message classifier for the Messenger flow.

Supersedes the older `query_rewriter`. Runs BEFORE follow-up matcher +
intent classifier when a short/mid-length customer message arrives on top
of an active session with prior product context.

Purpose: decide in ONE structured LLM call what the customer's short
message means — a fresh product search? a refinement of the prior list?
a greeting? — and either short-circuit with a canned reply or hand a
clean `text_for_search` to the existing cascade.

Output is a structured dict, not free-form text, so downstream branching
is deterministic:

    {"action": "search",            "query": "<english query>"}
    {"action": "reply",             "text":  "<bangla reply>", "log": "<tag>"}
    {"action": "order_status_prompt"}

Any LLM failure, JSON parse failure, or low-confidence classification
falls back to {"action": "search", "query": <raw text>} so the existing
cascade handles it — the classifier never breaks the reply.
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


# System prompt — see docs/DEVELOPMENT.md §3 for the "prompts stay in code"
# convention. Enumerates the type set and gives per-type examples so the LLM
# has a concrete template for each output shape.
_SYSTEM_PROMPT = """You classify short customer messages in a Bangladeshi Facebook Messenger grocery-store bot.
Given the last conversation turns and the products just shown, decide what the customer intends.

Output ONLY a JSON object with this exact schema (no markdown, no prose):
{
  "type": "fresh_search" | "refinement" | "show_more" | "greeting" | "small_talk" | "order_intent" | "order_status" | "unrelated",
  "rewritten": "<English query — REQUIRED for refinement / show_more / order_intent, OMIT otherwise>",
  "confidence": "high" | "low"
}

Type meanings:
- fresh_search: a standalone product noun unrelated to prior products ("apple", "milk", "oil?"). Do NOT rewrite. No `rewritten` field.
- refinement: narrows or modifies the prior products ("small", "1kg", "red", "cheaper", "ছোট size"). `rewritten` = an English search query combining the prior product's name + the modifier.
- show_more: wants more options of the same category ("more?", "another", "next", "আরও", "other options"). `rewritten` = a broadened English query like "more <category> options".
- greeting: hi / hello / thanks / ok / salam / bye. No `rewritten`.
- small_talk: chit-chat that is not a product action ("how are you?", "that's it?", "cool", "wow"). No `rewritten`.
- order_intent: customer says they'll buy or wants to place an order ("want", "buy", "নিবো", "kinbo", "nite chai", "place order"). `rewritten` = "I want to buy <product name from prior context>".
- order_status: asking about an existing order fuzzily ("kobe pabo?", "my order status?", "delivery kokhon?"). No `rewritten`.
- unrelated: off-topic / spam / not a shopping question ("what's the weather", random text). No `rewritten`.

Rules:
- Set confidence to "low" whenever the intent is ambiguous — downstream will fall through to the cascade.
- NEVER invent product names that aren't in "Last products shown".
- Preserve Bangla / Banglish semantics, but the `rewritten` field is always English.
- Output valid JSON only. Any deviation from the schema is treated as low-confidence.

Examples:
Last products shown: ["Cooking Oil - Soybean (500g/ml)", "Cooking Oil - Rice Bran (500g/ml)"]
Recent turns: [{"role":"user","text":"do you have oil?"}]

Input: "apple"       → {"type":"fresh_search","confidence":"high"}
Input: "oil?"        → {"type":"fresh_search","confidence":"high"}
Input: "1kg"         → {"type":"refinement","rewritten":"cooking oil 1kg","confidence":"high"}
Input: "cheaper"     → {"type":"refinement","rewritten":"cheapest cooking oil","confidence":"high"}
Input: "small"       → {"type":"refinement","rewritten":"cooking oil small size","confidence":"high"}
Input: "more?"       → {"type":"show_more","rewritten":"more cooking oil options","confidence":"high"}
Input: "hi"          → {"type":"greeting","confidence":"high"}
Input: "thanks"      → {"type":"greeting","confidence":"high"}
Input: "that's it?"  → {"type":"small_talk","confidence":"high"}
Input: "nibo"        → {"type":"order_intent","rewritten":"I want to buy Cooking Oil - Soybean (500g/ml)","confidence":"high"}
Input: "kobe pabo?"  → {"type":"order_status","confidence":"high"}
Input: "how's the weather" → {"type":"unrelated","confidence":"high"}
"""


_VALID_TYPES = frozenset({
    "fresh_search", "refinement", "show_more",
    "greeting", "small_talk", "order_intent", "order_status", "unrelated",
})


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[A-Za-z]+|[ঀ-৿]+", (text or "").lower())


def _should_classify(session, text: str) -> bool:
    """Only run the classifier when it can add value. A message with no session
    context can't be a refinement/show_more/order_intent, so we save the call."""
    if session is None:
        return False
    if not (session.last_search_results or session.recent_turns):
        return False
    tokens = _tokenize(text)
    if len(tokens) >= 8:
        # Long messages are self-contained enough for the existing pipeline.
        return False
    return True


def _search_fallback(text: str) -> dict:
    """The universal safe fallback — hand raw text to the cascade."""
    return {"action": "search", "query": text}


async def classify_and_route(db, page_id, session, raw_text: str) -> dict:
    """Return a routing decision for the incoming message.

    See module docstring for the four possible `action` shapes. Any error
    path returns {"action": "search", "query": raw_text} so the caller's
    normal pipeline handles it — the classifier never breaks the reply."""
    if not _should_classify(session, raw_text):
        return _search_fallback(raw_text)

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
                max_tokens=120,
            ),
            critical=True,
        )
    except CircuitOpenError:
        return _search_fallback(raw_text)
    except Exception:  # noqa: BLE001 — never break the reply on a classifier fault
        return _search_fallback(raw_text)

    try:
        raw_json = (response.choices[0].message.content or "").strip()
        parsed = json.loads(raw_json)
    except Exception:  # noqa: BLE001
        return _search_fallback(raw_text)

    _log_cost(db, page_id, response, raw_text, raw_json)

    ctype = parsed.get("type")
    conf = parsed.get("confidence", "low")
    rewritten = (parsed.get("rewritten") or "").strip()

    if ctype not in _VALID_TYPES or conf == "low":
        return _search_fallback(raw_text)

    if ctype == "greeting":
        return {"action": "reply", "text": msg.get("greeting.followup"), "log": "classifier:greeting"}
    if ctype == "small_talk":
        return {"action": "reply", "text": msg.get("smalltalk.acknowledge"), "log": "classifier:small_talk"}
    if ctype == "unrelated":
        return {"action": "reply", "text": msg.get("smalltalk.deflect"), "log": "classifier:unrelated"}
    if ctype == "order_status":
        return {"action": "order_status_prompt"}
    if ctype == "order_intent":
        # Rewritten looks like "I want to buy X". Hand it to the cascade so the
        # existing LLM intent classifier picks it up as `checkout_intent` and
        # runs the shared checkout block. Avoids duplicating the 80-line form
        # renderer here — a future refactor can extract that into a helper and
        # short-circuit directly.
        return {"action": "search", "query": rewritten or raw_text}
    if ctype in ("refinement", "show_more"):
        return {"action": "search", "query": rewritten or raw_text}
    if ctype == "fresh_search":
        return {"action": "search", "query": raw_text}

    # Belt-and-braces — shouldn't reach here given the enum check above.
    return _search_fallback(raw_text)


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
            operation="short_message_classifier",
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
