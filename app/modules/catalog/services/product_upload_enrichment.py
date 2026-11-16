"""Enrich a product: normalize (LLM) + embed (OpenAI) → mark its variant rows review_status=live.

A product with variants is enriched ONCE: the LLM sees the product name with its options
("Miniket Rice — Size: 1kg, 2kg, 3kg"), one embeddings request makes the vectors, and the result is written
to every variant row being approved. Live variants of the same product get the refreshed text and vectors
too, so a product's rows always agree. Price, discount and stock stay per variant.

Flow: admin approves (review_status=submitted → processing) → enrich_group() → live.
On failure: the product's variants are marked 'failed' together (admin can retry), FailedProduct logged.
"""
import json
import logging
import uuid
from decimal import Decimal
from app.integrations.openai_client import get_client
from app.integrations.redis_rate_limiter import acquire_llm_sync, acquire_embed_sync
from sqlalchemy.orm import Session
from app import models
from app.modules.catalog.repositories import product_repo
from app.modules.catalog.services import attribute_service, failed_product_service
from app.modules.pages.services import page_service
from app.modules.catalog.services.cost_calculator import calculate_actual_costs
from app.modules.catalog.services.attribute_schemas import schemas as _schemas
from app.constants import ReviewStatus, NormalizationTier, NormalizationStatus, FailedProductErrorType

logger = logging.getLogger(__name__)

ENRICHABLE = (ReviewStatus.SUBMITTED, ReviewStatus.PROCESSING)
# Variant rows whose options the prompt lists: the ones being approved now and the ones already live.
OPTION_SOURCES = (ReviewStatus.SUBMITTED, ReviewStatus.PROCESSING, ReviewStatus.LIVE)
MAX_OPTIONS_PER_ATTRIBUTE = 30


def product_options(db: Session, rows: list[models.Product]) -> dict[str, list[str]]:
    """{attribute name: [values in first-seen order]} over a product's variant rows."""
    names = {a.key: a.name for a in attribute_service.list_all_types(db)}
    out: dict[str, list[str]] = {}
    for row in rows:
        for key, value in (row.variant_attrs or {}).items():
            value = str(value or "").strip()
            if not value:
                continue
            values = out.setdefault(names.get(key, key), [])
            if value.lower() not in (v.lower() for v in values):
                values.append(value)
    return out


def options_text(options: dict[str, list[str]]) -> str:
    return "; ".join(f"{name}: {', '.join(values[:MAX_OPTIONS_PER_ATTRIBUTE])}" for name, values in options.items())


def _variant_rows(db: Session, targets: list[models.Product]) -> list[models.Product]:
    anchor = targets[0]
    if not anchor.group_key:
        return list(targets)
    rows = product_repo.group_rows(db, anchor.page_id, anchor.group_key, OPTION_SOURCES)
    seen = {r.id for r in rows}
    return rows + [t for t in targets if t.id not in seen]


def enrich_product(db: Session, product_id, job_id: uuid.UUID = None) -> models.Product | None:
    """Enrich one row (with the options of its whole product). Kept for single-row callers."""
    done = enrich_group(db, [product_id], job_id=job_id)
    return done[0] if done else None


def enrich_group(db: Session, product_ids: list, job_id: uuid.UUID = None,
                 mark_failed: bool = True) -> list[models.Product]:
    """Enrich the variant rows of ONE product with a single LLM call and a single embeddings request.

    All ids must belong to the same product group (or be one plain product). Returns the rows made live,
    or [] on failure. mark_failed=False leaves failed rows in 'processing' so the caller can retry and
    record the failure itself once its retries are spent.
    """
    targets = [p for p in (product_repo.get_by_id(db, i) for i in product_ids) if p is not None]
    skipped = [p for p in targets if p.review_status not in ENRICHABLE]
    for p in skipped:
        logger.error(f"[ENRICH] Product {p.id} not in enrichable state (got {p.review_status})")
    targets = [p for p in targets if p.review_status in ENRICHABLE]
    if not targets:
        logger.error(f"[ENRICH] Nothing to enrich for {product_ids}")
        return []

    anchor = targets[0]
    page_id = anchor.page_id
    target_ids = [p.id for p in targets]
    snapshot = [(p.id, p.product_name, p.category) for p in targets]
    base_name = (anchor.base_name or anchor.product_name).strip()
    logger.info(f"[ENRICH] Starting enrichment for {base_name!r}: {len(targets)} variant row(s)")

    def _update_progress(status_msg: str):
        if job_id:
            from app.modules.catalog.services import job_tracker_service
            for pid in target_ids:
                job_tracker_service.update_item_status(db, job_id, str(pid), "processing", status_msg)

    try:
        rows = _variant_rows(db, targets)
        options = options_text(product_options(db, rows))
        description = next((r.description for r in [anchor] + rows if (r.description or "").strip()), None)
        category = anchor.category or next((r.category for r in rows if r.category), None)

        _update_progress("LLM normalization in progress...")
        enriched_metadata, cost_usd, cost_bdt, _in, _out = _normalize(
            db, anchor, name=base_name, category=category, description=description, options=options)
        logger.info(f"[ENRICH] Normalized {base_name!r}")
        _update_progress("Generating embeddings...")

        texts = _search_texts(base_name, category, description, options, enriched_metadata)
        (vec_identity, vec_semantic, vec_full), emb_usd, emb_bdt, _tok = _embed_texts(
            db, anchor, [texts["identity"], texts["semantic"], texts["full"]],
        )
        cost_usd += emb_usd
        cost_bdt += emb_bdt
        logger.info(f"[ENRICH] Embeddings generated for {base_name!r}")
        _update_progress("Saving product...")

        share_usd = cost_usd / len(targets)
        share_bdt = cost_bdt / len(targets)
        vectors = (vec_identity, vec_semantic, vec_full)
        for row in rows:
            if row.id in target_ids:
                _apply(row, enriched_metadata, texts, vectors)
                row.cost_usd, row.cost_bdt = share_usd, share_bdt
                row.review_status = ReviewStatus.LIVE
            elif row.review_status == ReviewStatus.LIVE:
                _apply(row, enriched_metadata, texts, vectors)      # same product, refreshed options
        db.commit()

        try:
            from app.modules.billing.services import cost_log_service
            for pid in target_ids:
                cost_log_service.record_product_cost(db, page_id=page_id, product_id=pid,
                                                     cost_usd=share_usd, cost_bdt=share_bdt)
        except Exception:  # noqa: BLE001
            # The rows above are already committed — a cost-summary failure must never fail the product.
            # A failed flush leaves the session in "pending rollback"; roll back so it stays usable.
            logger.exception(f"[ENRICH] Failed to update page_cost_summary for {base_name!r}")
            db.rollback()

        # C1 — the product is now searchable; drop stale cached hits for this page.
        try:
            from app.modules.catalog.services.search import search_cache as _search_cache
            _search_cache.invalidate_page(str(page_id))
        except Exception:  # noqa: BLE001
            pass  # cache is a soft optimization; never fail the enrichment

        done = [p for p in (product_repo.get_by_id(db, i) for i in target_ids) if p is not None]
        logger.info(f"[ENRICH] {base_name!r} enriched once for {len(done)} variant row(s), marked live.")
        _update_progress("Done!")
        return done

    except Exception as e:
        logger.error(f"[ENRICH] Failed for {base_name!r} ({len(target_ids)} row(s)): {e}")
        db.rollback()
        if mark_failed:
            record_failure(db, page_id, snapshot, str(e), job_id,
                           error_details={"exception": type(e).__name__, "message": str(e)})
        return []


def record_failure(db: Session, page_id, snapshot: list[tuple], reason: str, job_id: uuid.UUID = None,
                   error_details: dict | None = None) -> None:
    """Mark a product's rows failed (only those still processing) and log each for the admin's failed list.
    snapshot: [(product id, product name, category)]."""
    try:
        for pid, _name, _cat in snapshot:
            stale = product_repo.get_by_id(db, pid)
            if stale and stale.review_status == ReviewStatus.PROCESSING:
                stale.review_status = ReviewStatus.FAILED
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
    for pid, name, category in snapshot:
        try:
            failed_product_service.record(
                db, page_id=page_id, upload_id=pid, product_name=name, category=category,
                stage="enrichment", reason=reason, error_type=FailedProductErrorType.TRANSIENT,
                error_details=error_details, upload_job_id=job_id,
            )
        except Exception:  # noqa: BLE001
            logger.exception(f"[ENRICH] Could not record the failure of {pid}")
            db.rollback()
        if job_id:
            from app.modules.catalog.services import job_tracker_service
            job_tracker_service.update_item_status(db, job_id, str(pid), "failed", reason)


def _search_texts(name: str, category: str | None, description: str | None, options: str,
                  enriched_metadata: dict) -> dict:
    """identity / semantic / full texts for the three vectors. The options go into identity and full
    so "5kg rice" or "red polo" still matches the product."""
    type_synonyms = [str(t).strip() for t in (enriched_metadata.get("product_type_synonyms") or []) if str(t).strip()]
    type_prefix = " ".join(type_synonyms[:8])
    identity = " | ".join(filter(None, [type_prefix, name, category or "", options])).strip()

    # Read every synonym bucket the enrichment JSON actually populates. Accept the legacy `synonyms_en` alias.
    english_syns   = enriched_metadata.get("synonyms_english") or enriched_metadata.get("synonyms_en") or []
    bangla_syns    = enriched_metadata.get("synonyms_bangla") or []
    banglish_syns  = enriched_metadata.get("synonyms_banglish") or []
    use_cases      = enriched_metadata.get("use_cases") or []
    bangla_terms   = enriched_metadata.get("bangla_search_terms") or []
    banglish_terms = enriched_metadata.get("banglish_search_terms") or []
    use_case_bn    = (enriched_metadata.get("use_case_bn") or "").strip()
    # Attributes (vertical-aware): flatten every string leaf and array value so descriptor queries
    # ("spicy", "vegan", "gaming laptop") hit the vector layer and the keyword layer.
    attributes = enriched_metadata.get("attributes") or {}
    attr_search_terms = enriched_metadata.get("attribute_search_terms") or []
    attr_words: list[str] = []
    for _v in attributes.values():
        if isinstance(_v, list):
            attr_words.extend(str(x) for x in _v if x is not None)
        elif isinstance(_v, (str, int, float, bool)) and _v not in (None, "", False):
            attr_words.append(str(_v))
    all_synonyms = english_syns + bangla_syns + banglish_syns

    semantic = (
        f"{' '.join(type_synonyms)} "
        f"{description or ''}. "
        f"Synonyms: {', '.join(all_synonyms)}. "
        f"Use cases: {', '.join(use_cases)}. "
        f"বাংলা: {', '.join(bangla_terms + banglish_terms)}. "
        f"Attributes: {', '.join(attr_words)}. "
        f"Descriptor phrases: {', '.join(attr_search_terms)}. "
        f"{use_case_bn}"
    ).strip()
    full = (f"{name} {category or ''} {description or ''} "
            + (f"Options: {options} " if options else "")
            + json.dumps(enriched_metadata, ensure_ascii=False))
    return {"identity": identity, "semantic": semantic, "full": full, "type_synonyms": type_synonyms}


def _apply(row: models.Product, enriched_metadata: dict, texts: dict, vectors: tuple) -> None:
    row.enriched_metadata = enriched_metadata
    row.normalization_tier = NormalizationTier.NORMAL
    row.normalization_status = NormalizationStatus.OK
    row.identity_text, row.semantic_text, row.full_text = texts["identity"], texts["semantic"], texts["full"]
    row.vec_identity, row.vec_semantic, row.vec_full = vectors
    row.product_type_synonyms = texts["type_synonyms"]
    # The vertical the LLM chose (validated in _normalize) — the search cascade boosts same-vertical hits.
    resolved = enriched_metadata.get("resolved_vertical")
    if resolved and isinstance(resolved, str):
        row.resolved_vertical = resolved.strip().lower() or None
    row.llm_model_used = "gpt-4o-mini"
    row.embedding_model_used = "text-embedding-3-small"
    row.version = (row.version or 0) + 1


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


def _normalize(db: Session, product: models.Product, *, name: str, category: str | None,
               description: str | None, options: str = "") -> tuple[dict, Decimal, Decimal, int, int]:
    """One LLM call for a whole product. `options` lists its variants ("Size: 1kg, 2kg; Colour: red")."""
    verticals = _resolve_page_verticals(db, product)
    single_vertical = verticals[0] if len(verticals) == 1 else None
    vertical_choice_instruction = (
        f'The page sells only "{single_vertical}", so set resolved_vertical to "{single_vertical}".'
        if single_vertical is not None
        else f'The page sells multiple types: {json.dumps(verticals)}. '
             f'Pick the ONE that best fits this specific product and set resolved_vertical to that key.'
    )
    schema_block = _build_vertical_prompt(verticals)

    options_block = (
        f"Options: {options}\n"
        "This is ONE product sold in these options; the customer picks one when ordering. Describe the product "
        "itself, true for every option. Put the option values in keywords, not in product_type_synonyms.\n"
        if options else ""
    )
    prompt = f"""Enrich this product with multilingual synonyms, use cases, and vertical-specific attributes.

Product: {name}
Category: {category}
Description: {description}
{options_block}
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
    response = get_client().chat.completions.create(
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
            "synonyms_english": [name],
            "synonyms_bangla": [], "synonyms_banglish": [],
            "use_cases": [], "keywords": [],
        }, cost_usd, cost_bdt, input_tokens, output_tokens


def _embed_texts(db: Session, product: models.Product, texts: list[str]) -> tuple[list[list], Decimal, Decimal, int]:
    """Embed several texts in one request. Returns vectors in input order."""
    acquire_embed_sync()
    response = get_client().embeddings.create(
        model="text-embedding-3-small",
        input=texts,
        dimensions=1536,
        timeout=30,
    )

    tokens = response.usage.prompt_tokens
    cost_usd, cost_bdt = calculate_actual_costs(0, 0, tokens)

    vectors = [d.embedding for d in sorted(response.data, key=lambda d: d.index)]
    return vectors, cost_usd, cost_bdt, tokens
