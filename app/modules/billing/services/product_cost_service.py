"""Real, bounded worst-case LLM cost per product enrichment.

Mirrors message_cost_service.py's approach exactly: since product upload
fields are already length-capped (product_upload_validation.py — name 200,
category 100, description 2500 chars) and every enrichment call site has an
explicit token ceiling, the worst-case cost of enriching ONE product is a
fixed, computable number — not a live average requiring reconciliation.

This was the missing half of the subscription profit calculator: server_
capacity_service.cost_per_product_bdt is STORAGE-only (real per-product disk
footprint x real cost-per-GB from Server Settings). It never included the
real LLM enrichment cost (1 normalize call + 3 embedding inputs per product,
tracked live per actual product in cost_calculator.py, but with no pre-
computable ceiling anyone had built for pricing purposes before this).

Call sites priced (see product_upload_enrichment.py::_normalize/_embed_texts):
  1. _normalize — gpt-4o-mini, input = static instructions + worst-case
     product fields (name/category/description at their caps) + a vertical
     schema block, capped output (max_tokens=700).
  2-4. _embed_texts, 3 inputs in one request (identity_text, semantic_text, full_text) —
     text-embedding-3-small. identity_text is tightly bounded (name +
     category + a few synonym words); semantic_text and full_text are
     LLM-output-derived, so each is bounded by the same 700-token ceiling
     that bounds the normalize call's own output (full_text literally
     embeds the enrichment JSON; semantic_text is built from the same
     fields) — using that as each one's ceiling is conservative-but-real,
     not a guess.

One input in this chain is NOT a hard platform limit: how many business
verticals a page has selected (schema_block scales with that count — up to
15 exist, see business_types.py). A shop realistically selects a handful,
not all 15, so this prices a PRACTICAL worst case (3 verticals, each
~250 tokens — measured against the real schema data, see
_SCHEMA_BLOCK_MAX_TOKENS) rather than the theoretical maximum, exactly the
same "worst REALISTIC case" principle message_cost_service uses for the
optional business_info call.
"""
from dataclasses import dataclass

from app.shared import llm_cost_tracker
from app.shared.token_estimator import count_tokens

# Field caps — product_upload_validation.py VALIDATION_RULES (enforced at
# product creation, see page_product_upload.py::create_product).
_PRODUCT_NAME_MAX_CHARS = 200
_CATEGORY_MAX_CHARS = 100
_DESCRIPTION_MAX_CHARS = 2500

# Output ceiling — product_upload_enrichment.py::_normalize's max_tokens.
_NORMALIZE_MAX_OUTPUT = 700

# Practical (not theoretical) vertical-schema ceiling — see module docstring.
_ASSUMED_MAX_VERTICALS = 3
_SCHEMA_BLOCK_TOKENS_PER_VERTICAL = 250

# Static instruction text surrounding the product fields + schema block in
# the real prompt (headers, step instructions, output-shape example) —
# measured against the actual template in _normalize, rounded up for safety.
_STATIC_INSTRUCTION_TOKENS = 350

_EMBEDDING_MODEL = "text-embedding-3-small"
_NORMALIZE_MODEL = "gpt-4o-mini"


@dataclass
class ProductLlmCostBreakdown:
    normalize_usd: float
    identity_embed_usd: float
    semantic_embed_usd: float
    full_embed_usd: float
    total_usd: float
    total_bdt: float


def _call_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    return llm_cost_tracker._cost(model, input_tokens, output_tokens)


def worst_case_product_llm_cost(usd_to_bdt: float = 120.0) -> ProductLlmCostBreakdown:
    """Worst-case LLM cost ceiling for enriching ONE product, given the
    Phase 2 field caps and each call site's real output cap."""

    product_fields_tokens = count_tokens(
        "x" * _PRODUCT_NAME_MAX_CHARS
        + "x" * _CATEGORY_MAX_CHARS
        + "x" * _DESCRIPTION_MAX_CHARS
    )
    schema_block_tokens = _ASSUMED_MAX_VERTICALS * _SCHEMA_BLOCK_TOKENS_PER_VERTICAL

    # 1. _normalize — gpt-4o-mini.
    normalize_input = _STATIC_INSTRUCTION_TOKENS + product_fields_tokens + schema_block_tokens
    normalize_usd = _call_cost_usd(_NORMALIZE_MODEL, normalize_input, _NORMALIZE_MAX_OUTPUT)

    # 2. identity_text embed — tightly bounded (name + category + a few
    #    synonym words), no LLM output involved.
    identity_tokens = count_tokens("x" * (_PRODUCT_NAME_MAX_CHARS + _CATEGORY_MAX_CHARS + 50))
    identity_embed_usd = _call_cost_usd(_EMBEDDING_MODEL, identity_tokens, 0)

    # 3-4. semantic_text / full_text embeds — LLM-output-derived, bounded by
    #      the same output ceiling that bounds the enrichment JSON itself.
    semantic_embed_usd = _call_cost_usd(_EMBEDDING_MODEL, _NORMALIZE_MAX_OUTPUT, 0)
    full_embed_usd = _call_cost_usd(_EMBEDDING_MODEL, _NORMALIZE_MAX_OUTPUT, 0)

    total_usd = normalize_usd + identity_embed_usd + semantic_embed_usd + full_embed_usd

    return ProductLlmCostBreakdown(
        normalize_usd=round(normalize_usd, 6),
        identity_embed_usd=round(identity_embed_usd, 6),
        semantic_embed_usd=round(semantic_embed_usd, 6),
        full_embed_usd=round(full_embed_usd, 6),
        total_usd=round(total_usd, 6),
        total_bdt=round(total_usd * usd_to_bdt, 4),
    )
