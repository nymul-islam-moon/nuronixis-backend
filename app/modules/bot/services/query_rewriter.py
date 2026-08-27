"""LLM-backed query rewriter for the messenger flow.

Runs BEFORE `try_resolve_followup` in messenger.process_messaging_event.
Only fires when:
  - QUERY_REWRITER_ENABLED is true (S0-Q2 flag)
  - the customer has an active ConversationSession with prior context
  - the incoming message looks like a follow-up (short, contains a pronoun /
    ordinal / price modifier, or is otherwise too vague to search directly)

Otherwise returns the raw query unchanged — no LLM call, no cost.

Output is ALWAYS an English string. The product catalog is English-only
(fixed system constraint); the LLM is instructed to translate Bangla and
Banglish into English so downstream search sees a canonical form. Bot
replies remain Bangla — only the internal search input is affected.

Follows the same call pattern as intent.py's Stage-2 LLM call:
  - `call_openai(lambda: ..., critical=True)` — bypasses cost cap, respects
    circuit breaker (S9.M3). Critical because this is on the webhook hot path.
  - `log_cost(...)` — every call logged for admin analytics (Q3).
  - Graceful degradation — CircuitOpenError, exceptions, empty output all
    fall back to the raw query.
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


_SYSTEM_PROMPT = """You rewrite customer chat queries into a standalone English product search query.

Rules:
- The input may be English, Bangla (Bengali script), or Banglish (romanized Bangla).
- Output MUST be plain English — the product catalog is English-only.
- Resolve pronouns (this, that, এটা, ওটা, oita, eta) and ordinals (first, প্রথম,
  second, দ্বিতীয়) using the recent conversation turns.
- Preserve size, color, quantity, and price constraints from the new query.
- If the new query is unrelated to prior turns, just translate it to English.
- Output ONLY the rewritten query — no JSON, no quotes, no explanation."""


# Cheap heuristic — reference / ordinal / price words that suggest a follow-up.
# Only these tokens trigger the LLM call; otherwise we save the money.
_REFERENCE_WORDS = frozenset({
    "this", "that", "it", "these", "those", "one", "them",
    "এটা", "ওটা", "এটার", "ওটার", "এই", "ওই", "সেটা", "টা",
    "eta", "ota", "oita", "otar", "etar",
})
_ORDINAL_WORDS = frozenset({
    "first", "second", "third", "fourth", "fifth", "last",
    "প্রথম", "দ্বিতীয়", "তৃতীয়", "চতুর্থ", "পঞ্চম", "শেষ",
    "প্রথমটা", "দ্বিতীয়টা", "শেষটা",
    "prothom", "ditio", "sesh", "prothomta", "seshta",
})
_PRICE_WORDS = frozenset({
    "cheap", "cheaper", "cheapest", "expensive", "costly", "budget",
    "সস্তা", "দামি", "কম", "বাজেট", "কম দামের",
    "shosta", "dami", "budget",
})


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[A-Za-z]+|[ঀ-৿]+", (text or "").lower())


def _should_rewrite(session, text: str) -> bool:
    """Return True when a rewrite is likely to improve resolution.

    Session-less messages have no history to resolve against. Long messages
    are self-contained. Only messages that either look like a follow-up OR
    are very short (< 4 tokens, could be an abbreviation like "ছোট size?")
    get the LLM call."""
    if session is None:
        return False
    if not (session.last_search_results or session.recent_turns):
        return False

    tokens = _tokenize(text)
    if len(tokens) >= 8:
        return False

    token_set = set(tokens)
    if token_set & _REFERENCE_WORDS:
        return True
    if token_set & _ORDINAL_WORDS:
        return True
    if token_set & _PRICE_WORDS:
        return True
    # Very short queries are usually refinements ("ছোট size?", "লাল টা"), so
    # attempt to rewrite them even without an explicit follow-up word.
    if len(tokens) <= 3:
        return True
    return False


async def rewrite_query(db, page_id, session, raw_query: str) -> tuple[str, bool]:
    """Return (english_query, rewriter_fired).

    Never raises — every failure path returns (raw_query, False)."""
    if not _should_rewrite(session, raw_query):
        return raw_query, False

    turns = list(session.recent_turns or [])[-4:]
    last_products = list(session.last_search_results or [])[:5]
    last_product_names = [
        p.get("product_name") for p in last_products if isinstance(p, dict) and p.get("product_name")
    ]

    user_msg = (
        f"Recent turns: {json.dumps(turns, ensure_ascii=False)}\n"
        f"Last products shown: {json.dumps(last_product_names, ensure_ascii=False)}\n"
        f"New query: {raw_query}"
    )

    try:
        response = call_openai(
            lambda: get_client_with_timeout().chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user",   "content": user_msg},
                ],
                temperature=0.1,
                max_tokens=60,
            ),
            critical=True,
        )
    except CircuitOpenError:
        return raw_query, False
    except Exception:  # noqa: BLE001 — never break the reply on a rewriter fault
        return raw_query, False

    try:
        rewritten = (response.choices[0].message.content or "").strip().strip('"').strip("'")
    except Exception:  # noqa: BLE001
        rewritten = ""

    if not rewritten:
        return raw_query, False

    # Cost logging — same pattern as intent.py and product_upload_enrichment.py.
    try:
        usage = getattr(response, "usage", None)
        if usage is not None:
            in_tok = getattr(usage, "prompt_tokens", 0) or 0
            out_tok = getattr(usage, "completion_tokens", 0) or 0
            cost_usd, cost_bdt = calculate_actual_costs(in_tok, out_tok, 0)
            log_cost(
                db=db,
                page_id=page_id,
                operation="query_rewrite",
                model="gpt-4o-mini",
                tokens_input=in_tok,
                tokens_output=out_tok,
                cost_usd=float(cost_usd),
                cost_bdt=float(cost_bdt),
                extra={"raw": raw_query[:200], "rewritten": rewritten[:200]},
                commit=False,
            )
    except Exception:  # noqa: BLE001
        pass

    return rewritten, True
