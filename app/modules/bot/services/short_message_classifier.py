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

Short-circuit policy: only `greeting` and `order_status` short-circuit
(low-damage-on-misfire replies). `small_talk` and `unrelated` outputs
also fall through to the cascade — the LLM sometimes mislabels real
product queries as chit-chat, and dismissing a real customer is a much
worse UX than a redundant intent-classifier LLM call.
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
- fresh_search: ANY message asking about products, whether by name ("apple"), by
  descriptor ("spicy", "sweet", "healthy", "vegan"), by category ("fruits"), or
  as a full question ("do you have salt", "any spicy noodles?", "got any bread?",
  "anything under 100 taka?"). Do NOT rewrite. No `rewritten` field.
- refinement: narrows or modifies the PRIOR products ("small", "1kg", "red",
  "cheaper", "ছোট size"). `rewritten` = an English search query combining the
  prior product's name/type + the modifier. Only fires when the message clearly
  references what was just shown.
- show_more: wants more of the same ("more?", "another", "next", "আরও",
  "other options"). `rewritten` = "more <category> options".
- greeting: pure greetings/thanks/bye — hi / hello / thanks / ok / salam / bye
  with NO product content. No `rewritten`.
- order_intent: explicit purchase intent ("want", "buy", "নিবো", "kinbo",
  "nite chai", "place order"). `rewritten` = "I want to buy <product from prior context>".
- order_status: asking about an existing order fuzzily ("kobe pabo?",
  "my order status?", "delivery kokhon?"). No `rewritten`.

STRICT RULES (violating these breaks customer trust):
- If in doubt whether it's a product query or chit-chat, ALWAYS choose fresh_search.
  A wrong fresh_search returns a polite "not found" reply; a wrong small_talk/greeting
  reply dismisses a real customer.
- ANY question containing "do you have", "any", "got", "have you", "kono", "achhe ki",
  "আছে কি" is a fresh_search unless it explicitly references the prior products.
- Descriptor words (spicy, sweet, sour, healthy, organic, vegan, gluten-free, halal,
  hot, mild, ঝাল, মিষ্টি, সুস্বাদু) are ALWAYS product content — treat as fresh_search
  if there's no prior product to refine, else refinement.
- Set confidence to "low" ONLY for genuinely ambiguous messages — downstream cascade will handle.
- NEVER invent product names that aren't in "Last products shown".
- Preserve Bangla / Banglish semantics, but `rewritten` field is always English.
- Output valid JSON only. Any deviation is treated as low-confidence.

Examples (prior context: last shown = ["Cooking Oil - Soybean (500g/ml)", "Cooking Oil - Rice Bran (500g/ml)"]):

Input: "apple"                        → {"type":"fresh_search","confidence":"high"}
Input: "oil?"                         → {"type":"fresh_search","confidence":"high"}
Input: "do you have salt"             → {"type":"fresh_search","confidence":"high"}
Input: "any spicy noodles?"           → {"type":"fresh_search","confidence":"high"}
Input: "got any bread?"               → {"type":"fresh_search","confidence":"high"}
Input: "do you have anything spicy"   → {"type":"fresh_search","confidence":"high"}
Input: "kono chocolate achhe?"        → {"type":"fresh_search","confidence":"high"}
Input: "vegan snacks?"                → {"type":"fresh_search","confidence":"high"}
Input: "gluten free options"          → {"type":"fresh_search","confidence":"high"}
Input: "what fruits do you sell"      → {"type":"fresh_search","confidence":"high"}
Input: "1kg"                          → {"type":"refinement","rewritten":"cooking oil 1kg","confidence":"high"}
Input: "cheaper"                      → {"type":"refinement","rewritten":"cheapest cooking oil","confidence":"high"}
Input: "small"                        → {"type":"refinement","rewritten":"cooking oil small size","confidence":"high"}
Input: "more?"                        → {"type":"show_more","rewritten":"more cooking oil options","confidence":"high"}
Input: "hi"                           → {"type":"greeting","confidence":"high"}
Input: "thanks"                       → {"type":"greeting","confidence":"high"}
Input: "salam"                        → {"type":"greeting","confidence":"high"}
Input: "nibo"                         → {"type":"order_intent","rewritten":"I want to buy Cooking Oil - Soybean (500g/ml)","confidence":"high"}
Input: "kobe pabo?"                   → {"type":"order_status","confidence":"high"}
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
        # Greeting patterns are the most stable — false positives are rare and
        # the reply ("হ্যাঁ বলুন, আর কিছু খুঁজছেন? 😊") is safe even when wrong.
        return {"action": "reply", "text": msg.get("greeting.followup"), "log": "classifier:greeting"}
    if ctype in ("small_talk", "unrelated"):
        # DELIBERATELY no short-circuit. LLMs mislabel legitimate product
        # queries as small_talk/unrelated (see conversations.jsonl 2026-09-07:
        # "do you have anything spicy" → classifier:unrelated → rude deflect
        # reply for what was clearly a real product query). Falling through to
        # the cascade + existing intent classifier is always safer: real
        # products get returned, genuine chit-chat lands on intent=unrecognized
        # or intent=identity_probe with domain-appropriate replies.
        return {"action": "search", "query": raw_text}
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
