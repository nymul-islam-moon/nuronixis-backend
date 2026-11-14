"""Enrich a Product row: normalize (LLM) + embed (OpenAI) → mark review_status=live.

Flow: admin approves product (review_status=submitted) → enrich_product() called →
      LLM normalise → 3×embed → update Product row in place → review_status=live.

On failure: review_status set to 'failed' (admin can retry), FailedProduct logged.
"""
import json
import logging
import os
import uuid
from decimal import Decimal
from app.integrations.openai_client import get_client
from app.integrations.redis_rate_limiter import acquire_llm_sync, acquire_embed_sync
from sqlalchemy.orm import Session
from app import models
from app.modules.catalog.repositories import product_repo
from app.modules.catalog.services import failed_product_service
from app.modules.pages.services import page_service
from app.modules.catalog.services.cost_calculator import calculate_actual_costs
from app.modules.catalog.services.attribute_schemas import schemas as _schemas
from app.constants import ReviewStatus, NormalizationTier, NormalizationStatus, FailedProductErrorType

logger = logging.getLogger(__name__)

api_key = os.getenv("OPEN_AI_API_KEY")
if not api_key:
    raise RuntimeError("OPEN_AI_API_KEY environment variable not set")

client = get_client()


def enrich_product(db: Session, product_id, job_id: uuid.UUID = None) -> models.Product | None:
    """Enrich a Product row: normalize → embed → update in place → review_status=live.

    On success: product.review_status = 'live', all vector columns populated.
    On failure: review_status set to 'failed', FailedProduct logged for admin.
    """
    logger.info(f"[ENRICH] Starting enrichment for product {product_id}")
    product = product_repo.get_by_id(db, product_id)
    if not product:
        logger.error(f"[ENRICH] Product {product_id} not found")
        return None

    if product.review_status not in (ReviewStatus.SUBMITTED, ReviewStatus.PROCESSING):
        logger.error(f"[ENRICH] Product {product_id} not in enrichable state (got {product.review_status})")
        return None

    total_cost_usd = Decimal("0")
    total_cost_bdt = Decimal("0")
    total_input_tokens = 0
    total_output_tokens = 0
    total_embedding_tokens = 0

    product_name = product.product_name
    category = product.category
    page_id = product.page_id

    def _update_progress(status_msg: str):
        if job_id:
            from app.modules.catalog.services import job_tracker_service
            job_tracker_service.update_item_status(db, job_id, str(product_id), "processing", status_msg)

    try:
        _update_progress("LLM normalization in progress...")

        enriched_metadata, llm_cost_usd, llm_cost_bdt, llm_in, llm_out = _normalize(db, product)
        total_cost_usd += llm_cost_usd
        total_cost_bdt += llm_cost_bdt
        total_input_tokens += llm_in
        total_output_tokens += llm_out
        logger.info(f"[ENRICH] Normalized {product_id}")
        _update_progress("Generating embeddings...")

        type_synonyms = enriched_metadata.get("product_type_synonyms") or []
        type_synonyms = [str(t).strip() for t in type_synonyms if str(t).strip()]

        type_prefix = " ".join(type_synonyms[:8])
        identity_text = " | ".join(filter(None, [
            type_prefix,
            product.product_name,
            product.category or "",
        ])).strip()

        # Read every synonym bucket the enrichment JSON actually populates.
        # Earlier revisions read `synonyms_en` which the LLM never returns —
        # semantic_text silently lost all synonym signal. Accept both key
        # spellings for older rows that may still carry the legacy alias.
        english_syns   = enriched_metadata.get("synonyms_english") or enriched_metadata.get("synonyms_en") or []
        bangla_syns    = enriched_metadata.get("synonyms_bangla") or []
        banglish_syns  = enriched_metadata.get("synonyms_banglish") or []
        use_cases      = enriched_metadata.get("use_cases") or []
        bangla_terms   = enriched_metadata.get("bangla_search_terms") or []
        banglish_terms = enriched_metadata.get("banglish_search_terms") or []
        use_case_bn    = (enriched_metadata.get("use_case_bn") or "").strip()
        # Attributes (Phase 2 — vertical-aware) — flatten every string leaf and
        # every array value into semantic_text so descriptor queries ("spicy",
        # "vegan", "gaming laptop", "moisturizer for oily skin") hit the vector
        # layer AND the keyword-contains layer via ILIKE. Deterministic filter
        # layer reads the structured JSON directly (product_search_repo.
        # find_by_attributes). This walk is schema-agnostic — works for grocery,
        # electronics, medicine, or any vertical the LLM produced.
        attributes = enriched_metadata.get("attributes") or {}
        attr_search_terms = enriched_metadata.get("attribute_search_terms") or []
        attr_descriptor_words: list[str] = []
        for _v in attributes.values():
            if isinstance(_v, list):
                attr_descriptor_words.extend(str(x) for x in _v if x is not None)
            elif isinstance(_v, (str, int, float, bool)) and _v not in (None, "", False):
                attr_descriptor_words.append(str(_v))

        all_synonyms = english_syns + bangla_syns + banglish_syns

        semantic_text = (
            f"{' '.join(type_synonyms)} "
            f"{product.description or ''}. "
            f"Synonyms: {', '.join(all_synonyms)}. "
            f"Use cases: {', '.join(use_cases)}. "
            f"বাংলা: {', '.join(bangla_terms + banglish_terms)}. "
            f"Attributes: {', '.join(attr_descriptor_words)}. "
            f"Descriptor phrases: {', '.join(attr_search_terms)}. "
            f"{use_case_bn}"
        ).strip()
        full_text = (
            f"{product.product_name} {product.category or ''} {product.description or ''} "
            + json.dumps(enriched_metadata, ensure_ascii=False)
        )

        # One embeddings request for all three vectors (S15): same tokens and
        # cost, a third of the HTTP round trips and rate-limit slots.
        (vec_identity, vec_semantic, vec_full), emb_usd, emb_bdt, emb_tok = _embed_texts(
            db, product, [identity_text, semantic_text, full_text],
        )
        total_cost_usd += emb_usd
        total_cost_bdt += emb_bdt
        total_embedding_tokens += emb_tok
        logger.info(f"[ENRICH] Embeddings generated for {product_id}")
        _update_progress("Saving product...")

        product.enriched_metadata = enriched_metadata
        product.normalization_tier = NormalizationTier.NORMAL
        product.normalization_status = NormalizationStatus.OK
        product.identity_text = identity_text
        product.semantic_text = semantic_text
        product.full_text = full_text
        product.vec_identity = vec_identity
        product.vec_semantic = vec_semantic
        product.vec_full = vec_full
        product.product_type_synonyms = type_synonyms
        # Phase 2 — persist the resolved_vertical the LLM chose (validated
        # against the page's business_types inside _normalize). Search cascade
        # uses this for soft same-vertical boosting.
        _resolved_v = enriched_metadata.get("resolved_vertical")
        if _resolved_v and isinstance(_resolved_v, str):
            product.resolved_vertical = _resolved_v.strip().lower() or None
        product.llm_model_used = "gpt-4o-mini"
        product.embedding_model_used = "text-embedding-3-small"
        product.cost_usd = total_cost_usd
        product.cost_bdt = total_cost_bdt
        product.review_status = ReviewStatus.LIVE
        product.version = (product.version or 0) + 1
        db.commit()
        db.refresh(product)

        try:
            from app.modules.billing.services import cost_log_service
            cost_log_service.record_product_cost(
                db, page_id=page_id, product_id=product.id,
                cost_usd=total_cost_usd, cost_bdt=total_cost_bdt,
            )
        except Exception:  # noqa: BLE001
            # The product row above is already committed — a cost-summary
            # failure here must never fail the product. But a failed flush
            # leaves the SQLAlchemy session in "pending rollback" state; any
            # later use of this session (retries, the next product in a
            # batch) throws "transaction has been rolled back" until we
            # explicitly roll back here. Without this, one page_cost_summary
            # race (two products for the same page finishing at once) used
            # to cascade into wrongly failing the product enrichment itself.
            logger.exception(f"[ENRICH] Failed to update page_cost_summary for {product_id}")
            db.rollback()

        # C1 — the product is now searchable; drop any stale cached hits
        # for this page. Lazy import keeps enrichment independent of the
        # search subpackage at module load time (worker-friendly).
        try:
            from app.modules.catalog.services.search import search_cache as _search_cache
            _search_cache.invalidate_page(str(product.page_id))
        except Exception:  # noqa: BLE001
            pass  # cache is a soft optimization; never fail the enrichment

        logger.info(f"[ENRICH] Product {product_id} enriched and marked live.")
        _update_progress("Done!")
        return product

    except Exception as e:
        logger.error(f"[ENRICH] Failed for product {product_id}: {e}")
        db.rollback()

        # Mark as failed so admin can see it and retry from the failed list.
        try:
            stale = product_repo.get_by_id(db, product_id)
            if stale and stale.review_status == ReviewStatus.PROCESSING:
                stale.review_status = ReviewStatus.FAILED
                db.commit()
        except Exception:
            pass

        failed_product_service.record(
            db,
            page_id=page_id,
            upload_id=product_id,
            product_name=product_name,
            category=category,
            stage="enrichment",
            reason=str(e),
            error_type=FailedProductErrorType.TRANSIENT,
            error_details={"exception": type(e).__name__, "message": str(e)},
            upload_job_id=job_id,
        )

        if job_id:
            from app.modules.catalog.services import job_tracker_service
            job_tracker_service.update_item_status(db, job_id, str(product_id), "failed", str(e))

        return None


_SENSITIVE_SAFETY_RULES = {
    "health_medicine": (
        "- HEALTH/MEDICINE SAFETY: never provide medical advice, diagnosis, or "
        "dosage recommendations. Only classify the product by its symptom_category, "
        "form, prescription flag, age_group, and storage. Keep descriptions factual."
    ),
    "adult_products": (
        "- ADULT PRODUCTS: use clinical, respectful terminology only. Never explicit. "
        "Default discretion=true unless the product's category is overtly non-discreet. "
        "Do NOT include any minors-related terms in synonyms or search phrases."
    ),
}


def _resolve_page_verticals(db: Session, product: models.Product) -> list[str]:
    """Return the list of business_types the product's page sells, filtered to
    keys the schema registry recognises. Defaults to ['general_mixed'] when the
    page has no BusinessProfile or all its types are unknown."""
    known = set(_schemas.known_verticals())
    page = page_service.get_page(db, product.page_id)
    if page is None or page.business_profile is None:
        return ["general_mixed"]
    raw = page.business_profile.business_types or []
    filtered = [v for v in raw if v in known]
    return filtered or ["general_mixed"]


def _build_vertical_prompt(verticals: list[str]) -> str:
    """Assemble the per-vertical schema descriptions + optional safety layers
    for the LLM prompt. When the page has ONE vertical, `resolved_vertical` is
    pre-decided; when multiple, the LLM picks one from the list."""
    blocks = []
    for v in verticals:
        blocks.append(f"### {v}\n{_schemas.describe_for_prompt(v)}")
    safety_lines = [_SENSITIVE_SAFETY_RULES[v] for v in _schemas.sensitive_hits(verticals)]
    safety = "\nSafety rules:\n" + "\n".join(safety_lines) if safety_lines else ""
    return "\n\n".join(blocks) + safety


def _normalize(db: Session, product: models.Product) -> tuple[dict, Decimal, Decimal, int, int]:
    verticals = _resolve_page_verticals(db, product)
    single_vertical = verticals[0] if len(verticals) == 1 else None
    vertical_choice_instruction = (
        f'The page sells only "{single_vertical}", so set resolved_vertical to "{single_vertical}".'
        if single_vertical is not None
        else f'The page sells multiple types: {json.dumps(verticals)}. '
             f'Pick the ONE that best fits this specific product and set resolved_vertical to that key.'
    )
    schema_block = _build_vertical_prompt(verticals)

    prompt = f"""Enrich this product with multilingual synonyms, use cases, and vertical-specific attributes.

Product: {product.product_name}
Category: {product.category}
Description: {product.description}

Context (fixed platform constraints):
- Product names are English (upload rule).
- Customers message in English, Bangla (Bengali script), or Banglish (romanized Bangla).
- The bot always replies in Bangla.

Step 1 — choose the vertical.
{vertical_choice_instruction}

Step 2 — fill the attributes.
Use ONLY the attribute keys defined in the chosen vertical's schema below. Do NOT include
keys from other verticals. Do NOT invent new tokens outside the listed vocab — that
breaks downstream deterministic filtering. Empty arrays / null are allowed and preferred
over guessing.

Vertical schemas available for this page:
{schema_block}

Generate JSON output with this exact shape:
{{
  "resolved_vertical": "<one of the page's business_types listed above>",
  "product_type_synonyms": ["exact type term", "Bengali term", "Banglish term", ...],
  "synonyms_bangla": ["নাম1", "নাম2"],
  "synonyms_english": ["name1", "name2"],
  "synonyms_banglish": ["name_banglish1", "name_banglish2"],
  "use_cases": ["use1", "use2"],
  "keywords": ["keyword1", "keyword2"],
  "material": "material if applicable",
  "season": "applicable season",
  "name_bn": "Bengali-script transliteration of the product name (phonetic, NOT a translation)",
  "name_banglish": "canonical Banglish form of the product name (lowercased, no diacritics)",
  "bangla_search_terms": ["8-12 Bengali-script phrases a customer might type"],
  "banglish_search_terms": ["6-8 romanized Bangla phrases the same customer might type"],
  "use_case_bn": "2-3 sentences (Bangla) describing when/why someone buys this product",
  "attributes": {{ ...only keys from the chosen vertical's schema, values from its vocab... }},
  "attribute_search_terms": ["6-12 natural-language phrases mixing English + Bangla + Banglish that describe this product BY ITS ATTRIBUTES rather than its name"]
}}

product_type_synonyms rules: 10-20 SPECIFIC terms naming only what this product physically IS.
Include English, Bengali script, and Banglish phonetic. No attributes (premium/fresh/organic),
no generics (product/item/goods). Examples:
"Keemun Black Tea" → ["black tea","tea","কালো চা","চা","keemun","kalo cha"]
"iPhone 15 Pro"    → ["iphone","smartphone","mobile phone","ফোন","মোবাইল"]
"Silk Saree"       → ["saree","silk saree","শাড়ি","সিল্ক শাড়ি"]

name_bn / name_banglish examples:
"Arong Full Cream Milk" → name_bn: "আরং ফুল ক্রিম মিল্ক", name_banglish: "arong full cream milk"
"Dell XPS 13"           → name_bn: "ডেল এক্সপিএস ১৩",       name_banglish: "dell xps 13"

bangla_search_terms example (for Arong Full Cream Milk):
  ["শিশুর দুধ","সকালের নাস্তা","পুষ্টিকর দুধ","ডেইরি পণ্য","ফুল ক্রিম মিল্ক"]
banglish_search_terms example:
  ["shishur dudh","sokaler nasta","dairy product","full cream milk"]

attribute_search_terms rules: describe the product BY ITS ATTRIBUTES rather than its name.
Mix English, Bangla, and Banglish. Focus on how customers ask when they don't know the
product name. Examples:
"Sriracha Sauce" (grocery) → ["spicy sauce","hot sauce","chili sauce","ঝাল সস","hot condiment","jhal shosh"]
"Dell XPS 13"    (electronics) → ["ultrabook","business laptop","student laptop","portable computer","office laptop","kaj er laptop"]
"Silk Saree"     (clothing_fashion) → ["silk saree","wedding saree","festive saree","পার্টি শাড়ি","biye r saree"]
"Paracetamol 500mg" (health_medicine) → ["fever tablet","headache tablet","জ্বরের ওষুধ","পেইন কিলার","body pain tablet"]

Attribute values MUST be lowercase, hyphenated (no spaces), and drawn ONLY from the
listed vocab for the chosen vertical. Making up new tokens breaks deterministic search.
"""

    acquire_llm_sync()
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": "You are a product enrichment AI for a multi-vertical Bangladeshi e-commerce platform. Generate multilingual product metadata in valid JSON, choosing vertical-specific attributes from the schemas provided."},
            {"role": "user", "content": prompt}
        ],
        max_tokens=700,
        temperature=0.3,
        timeout=30
    )

    input_tokens = response.usage.prompt_tokens
    output_tokens = response.usage.completion_tokens
    cost_usd, cost_bdt = calculate_actual_costs(input_tokens, output_tokens, 0)

    try:
        metadata = json.loads(response.choices[0].message.content)
        # Belt-and-braces — LLM occasionally returns a vertical outside the
        # page's business_types (or a typo). Force it back to a valid choice.
        rv = (metadata.get("resolved_vertical") or "").strip().lower()
        if rv not in verticals:
            metadata["resolved_vertical"] = verticals[0]
        return metadata, cost_usd, cost_bdt, input_tokens, output_tokens
    except (json.JSONDecodeError, AttributeError, IndexError):
        return {
            "resolved_vertical": verticals[0],
            "synonyms_english": [product.product_name],
            "synonyms_bangla": [], "synonyms_banglish": [],
            "use_cases": [], "keywords": [],
        }, cost_usd, cost_bdt, input_tokens, output_tokens


def _embed_texts(db: Session, product: models.Product, texts: list[str]) -> tuple[list[list], Decimal, Decimal, int]:
    """Embed several texts in one request. Returns vectors in input order."""
    acquire_embed_sync()
    response = client.embeddings.create(
        model="text-embedding-3-small",
        input=texts,
        dimensions=1536,
        timeout=30,
    )

    tokens = response.usage.prompt_tokens
    cost_usd, cost_bdt = calculate_actual_costs(0, 0, tokens)

    vectors = [d.embedding for d in sorted(response.data, key=lambda d: d.index)]
    return vectors, cost_usd, cost_bdt, tokens
