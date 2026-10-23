"""Real, bounded worst-case cost per customer message (Phase 2 — subscription
cost system fix).

Replaces the admin panel's hardcoded COST_PER_MESSAGE guess with a number
computed from the ACTUAL bounded pipeline: since Phase 2 also caps inbound
customer text at _MAX_INBOUND_MESSAGE_CHARS (orchestrator.py) and every LLM
call in the messenger path now has an explicit max_tokens ceiling, the
worst-case cost of one customer turn is a fixed, computable number — not a
live average that needs reconciliation.

The one text path exempt from _MAX_INBOUND_MESSAGE_CHARS is a recognized
checkout-form reply (orchestrator.py's has_form_signal check) — it's
naturally longer than a chat message, but it's parsed by regex only and
never reaches any LLM call, so it can't add to this worst-case number. A
separate, larger _MAX_INBOUND_HARD_CHARS ceiling still applies to it as a
pure size/DoS backstop, unrelated to LLM cost.

Call sites priced (see orchestrator.py's real call trace):
  1. query_analyzer.analyze     — gpt-4o-mini, capped output (query_analyzer.py)
  2. intent._embed (cache check) — text-embedding-3-small, one short call
  3. intent.classify_intent      — gpt-4o, capped output (intent.py)
  4. cascade adaptive embed_query — text-embedding-3-small, one call
  5. gates._answer_business_info_query — gpt-4o-mini, capped output (optional,
     only fires for business_info intent; included in the worst case since a
     single turn's intent is one of these paths, not both #3/#5 together —
     but we price it additively to stay conservative)

This intentionally prices the WORST realistic case (every optional call
fires), not an average, so "worst-case cost per message" is a true ceiling
you can check plans against — same bounded-by-design principle as product
uploads.
"""
import os
from dataclasses import dataclass

from app.shared import llm_cost_tracker
from app.shared.token_estimator import count_tokens
from app.modules.bot.services.intent import INTENT_SYSTEM_PROMPT
from app.modules.bot.services.messenger.orchestrator import _MAX_INBOUND_MESSAGE_CHARS


def usd_to_bdt_rate() -> float:
    """Same env-configurable rate token_estimator.py uses — the one shared
    source of truth for USD/BDT across every cost calculator (BundlePack
    profit calculator, server settings, top-up preview)."""
    try:
        return float(os.getenv("USD_TO_BDT_RATE", "120"))
    except (TypeError, ValueError):
        return 120.0


# Output ceilings — mirror the max_tokens actually set on each call site.
_QUERY_ANALYZER_MAX_OUTPUT = 350   # query_analyzer.py
_INTENT_CLASSIFY_MAX_OUTPUT = 250  # intent.py (Phase 2 addition)
_BUSINESS_INFO_MAX_OUTPUT = 200    # gates.py

# History context the classify call includes — up to 3 turns, 400 chars each
# (intent.py:_light_clean_query / classify_intent truncation).
_HISTORY_TURNS = 3
_HISTORY_CHARS_PER_TURN = 400

_EMBEDDING_MODEL = "text-embedding-3-small"


@dataclass
class MessageCostBreakdown:
    query_analyzer_usd: float
    intent_embed_cache_usd: float
    intent_classify_usd: float
    search_embed_usd: float
    business_info_usd: float
    total_usd: float
    total_bdt: float


def _call_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    # Reuses llm_cost_tracker's pricing table directly — it's the one table
    # with correct rates for every model actually in play here (gpt-4o
    # included, unlike the enrichment-only tables in
    # cost_calculator.py/token_estimator.py).
    return llm_cost_tracker._cost(model, input_tokens, output_tokens)


def worst_case_message_cost(usd_to_bdt: float = 120.0) -> MessageCostBreakdown:
    """Worst-case cost ceiling for ONE customer message turn, given the
    Phase 2 input cap and each call site's output cap. Deterministic — same
    inputs always produce the same number, no live measurement involved."""

    inbound_tokens = count_tokens("x" * _MAX_INBOUND_MESSAGE_CHARS)

    # 1. query_analyzer — short system+user prompt, capped output.
    qa_input = inbound_tokens + 150  # + query_analyzer's own instruction wrapper
    query_analyzer_usd = _call_cost_usd("gpt-4o-mini", qa_input, _QUERY_ANALYZER_MAX_OUTPUT)

    # 2. intent embedding-cache lookup — one short embedding call, no output tokens.
    intent_embed_cache_usd = _call_cost_usd(_EMBEDDING_MODEL, inbound_tokens, 0)

    # 3. intent.classify_intent — system prompt + up to 3 history turns + the message.
    system_tokens = count_tokens(INTENT_SYSTEM_PROMPT)
    history_tokens = count_tokens("x" * _HISTORY_CHARS_PER_TURN) * _HISTORY_TURNS
    classify_input = system_tokens + history_tokens + inbound_tokens
    intent_classify_usd = _call_cost_usd("gpt-4o", classify_input, _INTENT_CLASSIFY_MAX_OUTPUT)

    # 4. cascade adaptive embed_query — one embedding call on the (bounded) query text.
    search_embed_usd = _call_cost_usd(_EMBEDDING_MODEL, inbound_tokens, 0)

    # 5. business_info — full business-profile JSON + the question, capped output.
    #    Business profile fields are themselves admin-entered and not
    #    unbounded in practice; ~400 tokens is a realistic ceiling.
    business_info_input = 400 + inbound_tokens
    business_info_usd = _call_cost_usd("gpt-4o-mini", business_info_input, _BUSINESS_INFO_MAX_OUTPUT)

    total_usd = (
        query_analyzer_usd + intent_embed_cache_usd + intent_classify_usd
        + search_embed_usd + business_info_usd
    )

    return MessageCostBreakdown(
        query_analyzer_usd=round(query_analyzer_usd, 6),
        intent_embed_cache_usd=round(intent_embed_cache_usd, 6),
        intent_classify_usd=round(intent_classify_usd, 6),
        search_embed_usd=round(search_embed_usd, 6),
        business_info_usd=round(business_info_usd, 6),
        total_usd=round(total_usd, 6),
        total_bdt=round(total_usd * usd_to_bdt, 4),
    )
