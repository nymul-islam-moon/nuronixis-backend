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

Call sites priced (the AI engine, see bot/services/ai/engine.py):
  1. cascade adaptive embed_query  — text-embedding-3-small, one call
  2. the AI decision               — gpt-4o-mini, system prompt + chat context + message
  3. search_again (second pass)    — one more embedding and one more decision call
  4. gates._answer_business_info_query — gpt-4o-mini, capped output (shop questions)

Messages that are system commands (Place Order, `Product name (qty)`, order codes,
the order form) never reach an LLM and cost nothing; the light call used for noisy
customers is cheaper than the decision, so it is not additive for a normal customer.

This intentionally prices the WORST realistic case (every optional call
fires), not an average, so "worst-case cost per message" is a true ceiling
you can check plans against — same bounded-by-design principle as product
uploads.
"""
import os
from dataclasses import dataclass

from app.shared import llm_cost_tracker
from app.shared.token_estimator import count_tokens
from app.modules.bot.services.ai import decision as ai_decision
from app.modules.bot.services.messenger.pipeline.common import _MAX_INBOUND_MESSAGE_CHARS


def usd_to_bdt_rate() -> float:
    """Same env-configurable rate token_estimator.py uses — the one shared
    source of truth for USD/BDT across every cost calculator (BundlePack
    profit calculator, server settings, top-up preview)."""
    try:
        return float(os.getenv("USD_TO_BDT_RATE", "120"))
    except (TypeError, ValueError):
        return 120.0


# Output ceilings — mirror the max_tokens actually set on each call site.
_DECISION_MAX_OUTPUT = 500         # ai/engine.py
_BUSINESS_INFO_MAX_OUTPUT = 200    # gates.py

# What the decision call carries besides its instructions: shop settings, the last 6
# turns, the cart, the products shown and up to 8 candidate products (a ceiling).
_DECISION_CONTEXT_TOKENS = 1500

_EMBEDDING_MODEL = "text-embedding-3-small"


@dataclass
class MessageCostBreakdown:
    search_embed_usd: float
    decision_usd: float
    second_pass_usd: float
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
    """Worst-case cost ceiling for ONE customer message turn, given the input cap
    and each call site's output cap. Deterministic — same inputs always produce the
    same number, no live measurement involved."""

    inbound_tokens = count_tokens("x" * _MAX_INBOUND_MESSAGE_CHARS)

    # 1. candidate search — one embedding call on the (bounded) message.
    search_embed_usd = _call_cost_usd(_EMBEDDING_MODEL, inbound_tokens, 0)

    # 2. the AI decision — instructions + context + the message, capped output.
    instructions = count_tokens(ai_decision.build_system_prompt(["general_mixed"]))
    decision_input = instructions + _DECISION_CONTEXT_TOKENS + inbound_tokens
    decision_usd = _call_cost_usd("gpt-4o-mini", decision_input, _DECISION_MAX_OUTPUT)

    # 3. search_again — a second embedding and a second decision call.
    second_pass_usd = search_embed_usd + decision_usd

    # 4. shop information — full business-profile JSON + the question, capped output
    #    (~400 tokens is a realistic ceiling for the admin-entered profile).
    business_info_usd = _call_cost_usd("gpt-4o-mini", 400 + inbound_tokens, _BUSINESS_INFO_MAX_OUTPUT)

    total_usd = search_embed_usd + decision_usd + second_pass_usd + business_info_usd

    return MessageCostBreakdown(
        search_embed_usd=round(search_embed_usd, 6),
        decision_usd=round(decision_usd, 6),
        second_pass_usd=round(second_pass_usd, 6),
        business_info_usd=round(business_info_usd, 6),
        total_usd=round(total_usd, 6),
        total_bdt=round(total_usd * usd_to_bdt, 4),
    )
