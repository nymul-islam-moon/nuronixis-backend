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
from app.modules.catalog.repositories import failed_product_repo, product_repo
from app.shared.cost_logger import log_cost
from app.modules.catalog.services.cost_calculator import calculate_actual_costs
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
    product = db.query(models.Product).filter(models.Product.id == product_id).first()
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
        # Attributes (Phase 1) — structured descriptors. Flatten into semantic_text
        # so descriptor queries ("spicy", "vegan", etc.) hit the vector layer AND
        # the keyword-contains layer via ILIKE. Deterministic filter layer reads
        # the structured JSON directly (see product_search_repo.find_by_attributes).
        attributes = enriched_metadata.get("attributes") or {}
        attr_search_terms = enriched_metadata.get("attribute_search_terms") or []
        attr_descriptor_words = (
            (attributes.get("taste_descriptors") or [])
            + (attributes.get("flavor_profile") or [])
            + (attributes.get("dietary_tags") or [])
            + (attributes.get("cuisine") or [])
            + (attributes.get("meal_context") or [])
        )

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

        vec_identity, emb1_usd, emb1_bdt, emb1_tok = _embed_text(db, product, identity_text)
        vec_semantic, emb2_usd, emb2_bdt, emb2_tok = _embed_text(db, product, semantic_text)
        vec_full,     emb3_usd, emb3_bdt, emb3_tok = _embed_text(db, product, full_text)
        total_cost_usd += emb1_usd + emb2_usd + emb3_usd
        total_cost_bdt += emb1_bdt + emb2_bdt + emb3_bdt
        total_embedding_tokens += emb1_tok + emb2_tok + emb3_tok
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
        product.llm_model_used = "gpt-4o-mini"
        product.embedding_model_used = "text-embedding-3-small"
        product.cost_usd = total_cost_usd
        product.cost_bdt = total_cost_bdt
        product.review_status = ReviewStatus.LIVE
        product.version = (product.version or 0) + 1
        db.commit()
        db.refresh(product)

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
            stale = db.query(models.Product).filter(models.Product.id == product_id).first()
            if stale and stale.review_status == ReviewStatus.PROCESSING:
                stale.review_status = ReviewStatus.FAILED
                db.commit()
        except Exception:
            pass

        failed_product_repo.create(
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


def _normalize(db: Session, product: models.Product) -> tuple[dict, Decimal, Decimal, int, int]:
    prompt = f"""Enrich this product data with multilingual synonyms and use cases.

Product: {product.product_name}
Category: {product.category}
Description: {product.description}

Context (fixed system constraints):
- The product name is always English (upload rule).
- End customers ask in English, Bangla (Bengali script), or Banglish (romanized Bangla).
- The bot always replies in Bangla.

Generate JSON output:
{{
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
  "attributes": {{
    "taste_descriptors": ["spicy", "sweet", ...],
    "flavor_profile":    ["fiery", "mild", ...],
    "spice_level":       0,
    "sweetness_level":   0,
    "dietary_tags":      ["vegan", "gluten-free", "halal", "kosher", "organic", "dairy-free", "sugar-free", "low-sodium", "nut-free"],
    "cuisine":           ["asian", "bengali", "indian", ...],
    "meal_context":      ["breakfast", "snack", "dinner", "kids", "party"],
    "storage":           ["shelf-stable", "refrigerated", "frozen"],
    "package_form":      ["bottle", "packet", "canister", "sachet", "box", "jar"]
  }},
  "attribute_search_terms": ["6-12 natural-language phrases mixing English + Bangla + Banglish covering the attribute descriptors above"]
}}

product_type_synonyms rules: 10-20 SPECIFIC terms naming only what this product physically IS.
Include English, Bengali script, and Banglish phonetic. No attributes (premium/fresh/organic),
no generics (product/item/goods). Examples:
"Keemun Black Tea" → ["black tea","tea","কালো চা","চা","keemun","kalo cha"]
"iPhone 15 Pro" → ["iphone","smartphone","mobile phone","ফোন","মোবাইল"]
"Dark Chocolate" → ["chocolate","dark chocolate","চকোলেট","cocoa","candy"]

name_bn / name_banglish examples:
"Arong Full Cream Milk" → name_bn: "আরং ফুল ক্রিম মিল্ক", name_banglish: "arong full cream milk"
"Dark Chocolate 70%"    → name_bn: "ডার্ক চকোলেট ৭০%",       name_banglish: "dark chocolate 70%"

bangla_search_terms example (for Arong Full Cream Milk):
  ["শিশুর দুধ","সকালের নাস্তা","পুষ্টিকর দুধ","ডেইরি পণ্য","ফুল ক্রিম মিল্ক"]
banglish_search_terms example:
  ["shishur dudh","sokaler nasta","dairy product","full cream milk"]
use_case_bn example:
  "সকালের নাস্তায় বা শিশুদের জন্য পুষ্টিকর দুধ। প্রোটিন ও ক্যালসিয়ামের ভালো উৎস।"

attributes rules:
- taste_descriptors: pick 0-5 from a wide vocabulary (spicy, hot, sweet, sour, bitter,
  savory, tangy, umami, salty, smoky, creamy, fresh, rich, mild). Skip if not applicable.
- flavor_profile: 0-3 broader impressions (fiery, peppery, nutty, floral, herbal, fruity,
  earthy, malty, buttery, citrusy, chocolatey). Skip if not applicable.
- spice_level: integer 0 (none) to 5 (very hot). Use 0 for non-food or unspiced items.
- sweetness_level: integer 0 (none) to 5 (very sweet). Use 0 for savory / non-food items.
- dietary_tags: only include tags that are TRUE for this product (never guess). Common
  set: vegan, vegetarian, gluten-free, halal, kosher, organic, dairy-free, sugar-free,
  low-sodium, nut-free, keto, low-carb. Empty array if none apply.
- cuisine: 0-3 broad cuisines (asian, bengali, indian, thai, chinese, italian, mexican,
  japanese, mediterranean, american, continental, middle-eastern, fusion). Empty if generic.
- meal_context: 0-4 contexts (breakfast, lunch, dinner, snack, dessert, tea-time, kids,
  party, ramadan, iftar, quick-meal). Empty if generic.
- storage: EXACTLY ONE of shelf-stable, refrigerated, or frozen. Required.
- package_form: EXACTLY ONE (bottle, can, packet, canister, sachet, box, jar, tube,
  pouch, tray). Required if identifiable, else omit.
- All attribute values MUST be lowercase, hyphenated (never spaces), from these vocabularies.
  Making up new tokens breaks downstream deterministic filtering.

attribute_search_terms rules: 6-12 natural-language phrases that describe the product
BY ITS ATTRIBUTES rather than its name. Mix English, Bangla script, and Banglish. Focus
on how customers would ask when they don't know the product name.
Examples:
"Sriracha Sauce" attribute_search_terms:
  ["spicy sauce","hot sauce","chili sauce","ঝাল সস","hot condiment","spicy topping","jhal shosh","ঝাল কিছু"]
"Vegan Dark Chocolate 70%" attribute_search_terms:
  ["vegan chocolate","dairy free chocolate","dark chocolate","vegan mishti","ভেগান চকলেট","dairy free mishti"]
"""

    acquire_llm_sync()
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": "You are a product enrichment AI. Generate multilingual product metadata in valid JSON."},
            {"role": "user", "content": prompt}
        ],
        max_tokens=600,
        temperature=0.3,
        timeout=30
    )

    input_tokens = response.usage.prompt_tokens
    output_tokens = response.usage.completion_tokens
    cost_usd, cost_bdt = calculate_actual_costs(input_tokens, output_tokens, 0)

    log_cost(db=db, page_id=product.page_id, operation="product_enrich_normalize",
             model="gpt-4o-mini", tokens_input=input_tokens, tokens_output=output_tokens,
             cost_usd=float(cost_usd), cost_bdt=float(cost_bdt))

    try:
        metadata = json.loads(response.choices[0].message.content)
        return metadata, cost_usd, cost_bdt, input_tokens, output_tokens
    except (json.JSONDecodeError, AttributeError, IndexError):
        return {
            "synonyms_english": [product.product_name],
            "synonyms_bangla": [], "synonyms_banglish": [],
            "use_cases": [], "keywords": []
        }, cost_usd, cost_bdt, input_tokens, output_tokens


def _embed_text(db: Session, product: models.Product, text: str) -> tuple[list, Decimal, Decimal, int]:
    acquire_embed_sync()
    response = client.embeddings.create(
        model="text-embedding-3-small",
        input=text,
        dimensions=1536,
        timeout=30,
    )

    tokens = response.usage.prompt_tokens
    cost_usd, cost_bdt = calculate_actual_costs(0, 0, tokens)

    log_cost(db=db, page_id=product.page_id, operation="product_embed_vector",
             model="text-embedding-3-small", tokens_input=tokens, tokens_output=0,
             cost_usd=float(cost_usd), cost_bdt=float(cost_bdt))

    return response.data[0].embedding, cost_usd, cost_bdt, tokens
