"""Tiktoken-based pre-flight for the enrichment pipeline.

Every enrichment call is priced before it's sent so we know exactly what a
row / batch will cost, and so we never submit a batch that would overflow
the model's context window (blueprint appendix B (Gate G4)).

Contracts used elsewhere:
    count_tokens(text)                 → int
    estimate_input_tokens_for_row(row) → int   (input side, per row)
    ESTIMATED_OUTPUT_TOKENS_PER_ROW    → int   (output-side reservation per row)
    plan_enrichment_batches(rows)      → list[BatchPlan]
    estimate_cost(input_tokens, output_tokens, model="gpt-4o-mini") → (usd, bdt)
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any
import logging

logger = logging.getLogger(__name__)

# Lazy tiktoken load — cached at module level after first use. If tiktoken is
# not installed for some reason, we fall back to a rough char/4 estimate so
# the pipeline still runs (with a note in cost_logs metadata).
try:
    import tiktoken
    _ENC = tiktoken.get_encoding("o200k_base")  # matches gpt-4o family
    _TIKTOKEN_OK = True
except Exception as _exc:                                    # pragma: no cover
    logger.warning(f"[TOKEN_ESTIMATOR] tiktoken unavailable ({_exc}); using char/4 fallback")
    _ENC = None
    _TIKTOKEN_OK = False


# ── Constants ────────────────────────────────────────────────────────────
# gpt-4o-mini pricing (August 2026 anchor). The adaptive normalizer pipeline
# uses gpt-4o-mini exclusively (see app/services/adaptive/normalizer.py); the
# pre-flight cost estimates therefore price against mini, not the flagship
# gpt-4o rate. Update these as OpenAI changes them.
MINI_INPUT_USD_PER_M  = 0.15
MINI_OUTPUT_USD_PER_M = 0.60

# Backward-compatibility aliases — older callers that imported GPT4O_*
# constants still work but now reflect the actual pipeline cost.
GPT4O_INPUT_USD_PER_M  = MINI_INPUT_USD_PER_M
GPT4O_OUTPUT_USD_PER_M = MINI_OUTPUT_USD_PER_M

# Practical safe cap on total prompt tokens per call. gpt-4o-mini's window is
# 128K but we stay well below to leave headroom for the output and to keep
# latency reasonable.
SAFE_INPUT_TOKENS = 15000

# Rough per-row output reservation. The adaptive normalizer's per-tier
# response caps out well under this (thin 400 tokens, normal 800, heavy_chunk
# 400 per chunk) — 700 leaves headroom without over-reserving.
ESTIMATED_OUTPUT_TOKENS_PER_ROW = 700

# Master-plan default: 2 rows per batch, shrink to 1 if the pair would
# blow the safe cap.
HARD_MAX_BATCH = 2

# One-time cost of the enrichment system prompt. Computed lazily from the
# actual prompt so if the prompt is edited the estimate stays accurate.
_SYSTEM_PROMPT_TOKENS: int | None = None


def _system_prompt_tokens() -> int:
    """Approximate token cost of the adaptive normalizer's system prompt.
    Uses the live prompt so edits stay reflected in the estimate."""
    global _SYSTEM_PROMPT_TOKENS
    if _SYSTEM_PROMPT_TOKENS is not None:
        return _SYSTEM_PROMPT_TOKENS
    try:
        from app.modules.catalog.services.search.adaptive.normalizer import _BASE_SYSTEM_PROMPT
        _SYSTEM_PROMPT_TOKENS = count_tokens(_BASE_SYSTEM_PROMPT)
    except Exception:
        _SYSTEM_PROMPT_TOKENS = 400  # safe fallback (adaptive prompt is smaller than the old merged one)
    return _SYSTEM_PROMPT_TOKENS


def count_tokens(text: str) -> int:
    """Encode + count tokens. Falls back to char/4 if tiktoken is missing."""
    if not text:
        return 0
    if _TIKTOKEN_OK:
        return len(_ENC.encode(text))
    return max(1, len(text) // 4)


def estimate_input_tokens_for_row(row: dict[str, Any]) -> int:
    """Approximate the input-token contribution of a single row when serialized
    as JSON in the user message. Wrapping brackets and commas are amortized
    inside the JSON dump; a small overhead (5) covers list punctuation."""
    return count_tokens(json.dumps(row, ensure_ascii=False, default=str)) + 5


def estimate_cost(input_tokens: int, output_tokens: int, model: str = "gpt-4o-mini") -> tuple[float, float]:
    """Return (cost_usd, cost_bdt) for a projected call. Priced against
    gpt-4o-mini because that is what the adaptive pipeline actually calls."""
    usd = (input_tokens / 1_000_000) * MINI_INPUT_USD_PER_M \
        + (output_tokens / 1_000_000) * MINI_OUTPUT_USD_PER_M
    try:
        rate = float(os.getenv("USD_TO_BDT_RATE", "120"))
    except Exception:
        rate = 120.0
    return round(usd, 6), round(usd * rate, 4)


@dataclass
class BatchPlan:
    """One planned enrichment call. `oversized` = the batch contains at least
    one row too big to safely send even alone; caller should route those rows
    to failed_products instead of calling the LLM."""
    row_indices: list[int]                    # positions in the caller's list
    projected_input_tokens: int
    projected_output_tokens: int
    projected_cost_usd: float
    projected_cost_bdt: float
    oversized: bool = False
    oversized_reason: str = ""


def plan_enrichment_batches(rows: list[dict], max_batch: int = HARD_MAX_BATCH) -> list[BatchPlan]:
    """Group rows into dynamically-sized batches (up to `max_batch`) that fit
    under SAFE_INPUT_TOKENS. Rows that alone exceed the cap are returned as
    single-row `oversized=True` plans so the caller can send them to
    failed_products without spending a token."""
    if not rows:
        return []

    row_input = [estimate_input_tokens_for_row(r) for r in rows]
    plans: list[BatchPlan] = []
    i = 0
    sys_tokens = _system_prompt_tokens()

    while i < len(rows):
        # Single-row overflow check first.
        if row_input[i] + sys_tokens + ESTIMATED_OUTPUT_TOKENS_PER_ROW > SAFE_INPUT_TOKENS:
            reason = (
                f"Row would require ~{row_input[i]} input tokens alone, exceeding "
                f"the safe cap ({SAFE_INPUT_TOKENS - sys_tokens - ESTIMATED_OUTPUT_TOKENS_PER_ROW}). "
                "Shorten the description / attributes."
            )
            usd, bdt = estimate_cost(row_input[i] + sys_tokens,
                                     ESTIMATED_OUTPUT_TOKENS_PER_ROW)
            plans.append(BatchPlan(
                row_indices=[i],
                projected_input_tokens=row_input[i] + sys_tokens,
                projected_output_tokens=ESTIMATED_OUTPUT_TOKENS_PER_ROW,
                projected_cost_usd=usd, projected_cost_bdt=bdt,
                oversized=True, oversized_reason=reason,
            ))
            i += 1
            continue

        # Try to fill up to max_batch rows, but stop early if the total would
        # bust the safe cap.
        end = i + 1
        while end - i < max_batch and end < len(rows):
            projected_input = sys_tokens + sum(row_input[i:end + 1])
            projected_output = ESTIMATED_OUTPUT_TOKENS_PER_ROW * (end - i + 1)
            if projected_input + projected_output > SAFE_INPUT_TOKENS:
                break
            end += 1
        batch_input = sys_tokens + sum(row_input[i:end])
        batch_output = ESTIMATED_OUTPUT_TOKENS_PER_ROW * (end - i)
        usd, bdt = estimate_cost(batch_input, batch_output)
        plans.append(BatchPlan(
            row_indices=list(range(i, end)),
            projected_input_tokens=batch_input,
            projected_output_tokens=batch_output,
            projected_cost_usd=usd, projected_cost_bdt=bdt,
        ))
        i = end

    return plans
