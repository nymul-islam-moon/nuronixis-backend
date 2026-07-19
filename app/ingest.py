"""Product ingest pipeline: normalization (Azure) → enrichment (PAID OpenAI GPT-4o) → embeddings (OpenAI).

Entry points used by main.py:
    validate_rows(df)           -> dict               # row-level validation
    normalize_batch(rows)       -> list[dict]         # cleaned fields + search_text
    enrich_batch(rows)          -> list[dict]         # PAID GPT-4o semantic enrichment
    create_combined_search_text -> str                # merge original + enrichment
    embed_texts(texts)          -> list[list[float]]  # 3072-dim vectors
"""
import os
import json
import re

import pandas as pd
from openai import AzureOpenAI, OpenAI
from app import data_enrichment

EMBEDDING_MODEL = "text-embedding-3-large"
EMBEDDING_DIM = 3072

REQUIRED_FIELDS = ["product_name", "category", "price", "stock", "description", "post_link"]

BANGLA_DIGIT_MAP = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

NORMALIZE_SYSTEM_PROMPT = """You are a product data normalization assistant for a bilingual (Bangla + English)
e-commerce catalog. You will receive a JSON array of raw product rows. For EACH row, return an object with
exactly these keys: product_name, category, price, stock, description, post_link, attributes, search_text, enriched_metadata

Rules:
- product_name, category, description, post_link: fix obvious spelling/typo mistakes only in text fields.
  Do NOT translate or rewrite them into a different language — keep them in whatever language(s)/script
  the seller originally used (Bangla, English, or Banglish/phonetic-mixed). Only correct typos and normalize
  casing/spacing. Post links should be passed through as-is without modification.
- First, detect whether each row's text is Bangla, English, or Banglish (mixed/phonetic) — use that to decide
  what the "other language" version should look like for search_text.
- price: a plain number (no currency symbols).
- stock: a plain integer.
- post_link: pass through the social media link as-is (no modification).
- attributes: pass through the given attributes object, cleaning values but keeping all original keys.
- search_text: a rich, BILINGUAL enriched string that includes:
    * the product name in BOTH Bangla and English forms (translate/transliterate as needed — regardless of
      which language the original product_name was written in)
    * the category in BOTH Bangla and English forms
    * key descriptive terms, synonyms, and use-cases in BOTH languages
  so a Bangla search query can match a listing the seller wrote in English, and vice versa. Example: a
  product named "Black Winter Boot" (English-only) becomes a search_text like
  "black winter boot leather জুতা শীতকালীন বুট কালো চামড়া winter cold warm snow".
- enriched_metadata: a JSON object (NOT a string) containing:
    * "synonyms": array of alternative names/spellings in both languages (e.g., ["rice", "চাল", "basmati"])
    * "bengali_translations": array of key terms in Bengali script
    * "banglish_variants": array of phonetic/Banglish spellings (e.g., "chikpea" for "chickpea")
    * "keywords": array of searchable keywords extracted from description
    * "language_detected": string indicating "bengali", "english", or "banglish"

Output STRICT JSON only: a single JSON array, same order and same length as the input, no prose, no markdown
fences, no explanations."""


def convert_bangla_digits(value) -> str:
    """Convert Bangla-Indic digits (০-৯) to ASCII digits in a value's string form."""
    if value is None:
        return ""
    return str(value).translate(BANGLA_DIGIT_MAP)


def parse_number(value):
    """Parse a value (possibly containing Bangla-Indic digits) as a float. None if empty/unparseable."""
    text = convert_bangla_digits(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def lowercase_row(row: dict) -> dict:
    """Lowercase product_name/category/description and the attribute dict's keys
    + string values, before the row ever reaches normalize_batch(). Bengali script
    has no case (.lower() is a no-op on those characters), so this only affects
    ASCII/Latin letters — no data loss. price/stock are untouched (not in this
    dict's numeric fields to begin with; discount_price is handled separately in
    main.py from the raw CSV row)."""
    lowered = dict(row)
    for field in ("product_name", "category", "description"):
        value = lowered.get(field)
        if isinstance(value, str):
            lowered[field] = value.lower()

    attributes = lowered.get("attributes")
    if isinstance(attributes, dict):
        lowered["attributes"] = {
            (k.lower() if isinstance(k, str) else k): (v.lower() if isinstance(v, str) else v)
            for k, v in attributes.items()
        }
    return lowered


def validate_rows(df: pd.DataFrame) -> dict:
    """Row-level validation of the 6 mandatory fields (product_name, category, price, stock,
    description, post_link) plus the optional discount_price column. Runs BEFORE any LLM/DB
    work — a single invalid row rejects the whole upload.

    Blank rows (df.dropna(how='all')) are dropped first and are NOT counted as errors;
    remaining rows are numbered 1-indexed by their position after that drop, matching
    what the seller sees in their spreadsheet (row 1 = first product row after header).
    """
    df = df.dropna(how="all").reset_index(drop=True)
    column_map = {c.strip().lower(): c for c in df.columns}
    has_discount_column = "discount_price" in column_map

    errors = []
    for position, row in enumerate(df.to_dict(orient="records"), start=1):
        issues = []

        def _get(field):
            col = column_map.get(field)
            value = row.get(col) if col else None
            return None if value is None or (isinstance(value, float) and pd.isna(value)) else value

        product_name_raw = _get("product_name")
        product_name = str(product_name_raw).strip() if product_name_raw is not None else ""
        if not product_name:
            issues.append("product_name is missing or empty")

        category_raw = _get("category")
        category = str(category_raw).strip() if category_raw is not None else ""
        if not category:
            issues.append("category is missing or empty")

        price_value = parse_number(_get("price"))
        if price_value is None or price_value < 0:
            issues.append("price is missing or not a valid number")

        stock_value = parse_number(_get("stock"))
        if stock_value is None or stock_value < 0 or stock_value != int(stock_value):
            issues.append("stock is missing or not a valid whole number")

        description_raw = _get("description")
        description = str(description_raw).strip() if description_raw is not None else ""
        if not description:
            issues.append("description is missing or empty")

        post_link_raw = _get("post_link")
        post_link = str(post_link_raw).strip() if post_link_raw is not None else ""
        if not post_link:
            issues.append("post_link is missing or empty")

        if has_discount_column:
            discount_raw = _get("discount_price")
            if discount_raw is not None and str(discount_raw).strip():
                discount_value = parse_number(discount_raw)
                if discount_value is None or discount_value <= 0 or (price_value is not None and discount_value > price_value):
                    price_display = price_value if price_value is not None else _get("price")
                    issues.append(f"discount_price ({discount_raw}) is invalid or greater than price ({price_display})")

        if issues:
            errors.append({"row": position, "product_name": product_name or None, "issues": issues})

    return {
        "valid": len(errors) == 0,
        "total_rows": len(df),
        "invalid_row_count": len(errors),
        "errors": errors,
    }


def _get_azure_client() -> AzureOpenAI:
    return AzureOpenAI(
        api_key=os.getenv("AZURE_OPENAI_API_KEY"),
        azure_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT"),
        api_version=os.getenv("AZURE_OPENAI_API_VERSION"),
    )


def _get_openai_client() -> OpenAI:
    return OpenAI(api_key=os.getenv("OPEN_AI_API_KEY"))


def _strip_code_fences(text: str) -> str:
    text = text.strip()
    match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    return match.group(1) if match else text


def _fallback_row(row: dict) -> dict:
    fallback = dict(row)
    fallback["search_text"] = " ".join(
        str(v) for v in (row.get("product_name"), row.get("category"), row.get("description")) if v
    )
    return fallback


def normalize_batch(rows: list[dict]) -> list[dict]:
    """Normalize ~15 rows in one Azure gpt-4o call. Falls back to a simple
    concatenated search_text per row on any API/parse failure."""
    if not rows:
        return []

    try:
        client = _get_azure_client()
        deployment = os.getenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4o")
        response = client.chat.completions.create(
            model=deployment,
            messages=[
                {"role": "system", "content": NORMALIZE_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(rows, default=str)},
            ],
            temperature=0.2,
        )
        content = response.choices[0].message.content
        parsed = json.loads(_strip_code_fences(content))
        if not isinstance(parsed, list) or len(parsed) != len(rows):
            raise ValueError(f"expected {len(rows)} normalized rows, got {parsed!r}")
        return parsed
    except Exception as e:
        print(f"[INGEST] normalize_batch failed, using fallback search_text: {e}", flush=True)
        return [_fallback_row(row) for row in rows]


def embed_texts(texts: list[str]) -> list[list[float]]:
    """Embed a batch of texts with OpenAI text-embedding-3-large (3072-dim)."""
    if not texts:
        return []

    client = _get_openai_client()
    response = client.embeddings.create(
        model=EMBEDDING_MODEL,
        input=texts,
        dimensions=EMBEDDING_DIM,
    )
    return [item.embedding for item in response.data]


def expand_query(query: str) -> dict:
    """Pre-flight query expansion: extract keywords and add Bengali transliterations.

    Returns:
        dict with 'original', 'keywords', 'expanded_text' for enhanced embedding.
    """
    if not query or not query.strip():
        return {
            "original": query,
            "keywords": [],
            "expanded_text": query
        }

    try:
        client = _get_azure_client()
        deployment = os.getenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4o")

        expand_prompt = """Extract the key searchable terms and generate Bengali transliterations for this product query.

Return JSON with:
- keywords: array of important English keywords
- bengali_terms: array of Bengali translations of the keywords
- phonetic_variants: array of common spelling variants

Input query: "{}"

Return STRICT JSON only, no prose.""".format(query)

        response = client.chat.completions.create(
            model=deployment,
            messages=[
                {"role": "system", "content": "You are a search query expansion assistant for bilingual e-commerce."},
                {"role": "user", "content": expand_prompt}
            ],
            temperature=0.3,
        )

        content = response.choices[0].message.content
        parsed = json.loads(_strip_code_fences(content))

        keywords = parsed.get("keywords", [])
        bengali_terms = parsed.get("bengali_terms", [])
        variants = parsed.get("phonetic_variants", [])

        expanded_text = " ".join(
            [query] + keywords + bengali_terms + variants
        )

        return {
            "original": query,
            "keywords": keywords,
            "bengali_terms": bengali_terms,
            "variants": variants,
            "expanded_text": expanded_text
        }
    except Exception as e:
        print(f"[QUERY EXPAND] failed for query='{query}': {e}", flush=True)
        return {
            "original": query,
            "keywords": [],
            "expanded_text": query
        }


def enrich_batch(rows: list[dict]) -> list[dict]:
    """Enrich normalized rows using PAID OpenAI GPT-4o (semantic enrichment).

    This step takes normalized rows (with search_text already set) and calls the
    PAID OpenAI enrichment pipeline to generate comprehensive semantic metadata:
    - Synonyms in multiple languages
    - Translations and transliterations
    - Phonetic Banglish variants
    - Keywords and use-cases
    - Language detection

    Args:
        rows: List of normalized row dicts (from normalize_batch)

    Returns:
        List of rows with enriched_metadata populated (from PAID GPT-4o)
    """
    if not rows:
        return []

    # Build product-like dicts for enrichment (using normalized fields)
    products_for_enrichment = []
    for row in rows:
        products_for_enrichment.append({
            "product_name": row.get("product_name", ""),
            "category": row.get("category", ""),
            "description": row.get("description", ""),
            "quantity": row.get("stock", 0),  # For context only
            "price": row.get("price", 0),    # For context only
            "discount_price": None,           # From CSV, if present
        })

    # Call PAID GPT-4o enrichment pipeline
    enrichment_results = data_enrichment.enrich_product_batch(
        products_for_enrichment,
        batch_size=10
    )

    # Merge enrichment back into normalized rows
    enriched_rows = []
    for row, enrichment in zip(rows, enrichment_results):
        enriched_row = dict(row)
        enriched_row["enriched_metadata"] = enrichment
        enriched_rows.append(enriched_row)

    return enriched_rows


def create_combined_search_text(row: dict) -> str:
    """Create combined search text from original fields + enrichment for embedding.

    Merges:
    - Original product_name, category, description
    - Enriched synonyms, translations, transliterations
    - Use-case keywords

    Args:
        row: Row dict with original fields + enriched_metadata

    Returns:
        Combined search text optimized for embedding
    """
    parts = [
        row.get("product_name", ""),
        row.get("category", ""),
        row.get("description", ""),
    ]

    enriched = row.get("enriched_metadata", {})
    if isinstance(enriched, dict):
        parts.extend(enriched.get("synonyms", []))
        parts.extend(enriched.get("english_translations", []))
        parts.extend(enriched.get("bengali_translations", []))
        parts.extend(enriched.get("banglish_phonetic", []))
        parts.extend(enriched.get("category_aliases", []))
        parts.extend(enriched.get("keywords", []))
        parts.extend(enriched.get("use_cases", []))

    # Filter out empty strings and join
    combined = " ".join(
        str(p).strip() for p in parts if p and str(p).strip()
    )

    return combined
