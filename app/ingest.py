"""Product ingest pipeline: normalization → enrichment (merged gpt-4o call) → embeddings (OpenAI).

Entry points:
    validate_rows(df)           -> dict               # row-level validation
    normalize_batch(rows)       -> list[dict]         # cleaned fields + search_text
    create_combined_search_text -> str                # merge original + enrichment
    embed_texts(texts)          -> (list[list[float]], int)  # 3072-dim vectors + token count
    process_upload(...)                               # background task: normalize+embed+store
"""
import os
import json
import re
import time
import uuid
from decimal import Decimal

import pandas as pd
from openai import OpenAI
from app.database import SessionLocal
from app import models
from app.system_log import system_log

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
    """Normalize ~15 rows in one gpt-4o call. Falls back to a simple
    concatenated search_text per row on any API/parse failure."""
    if not rows:
        return []

    try:
        client = _get_openai_client()
        response = client.chat.completions.create(
            model="gpt-4o",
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


def embed_texts(texts: list[str]) -> tuple[list[list[float]], int]:
    """Embed a batch of texts with OpenAI text-embedding-3-large (3072-dim).

    Returns:
      (embeddings, total_tokens)
    """
    if not texts:
        return [], 0

    client = _get_openai_client()
    response = client.embeddings.create(
        model=EMBEDDING_MODEL,
        input=texts,
        dimensions=EMBEDDING_DIM,
    )
    return [item.embedding for item in response.data], response.usage.total_tokens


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
        client = _get_openai_client()

        expand_prompt ="""Extract the key searchable terms and generate Bengali transliterations for this product query.

Return JSON with:
- keywords: array of important English keywords
- bengali_terms: array of Bengali translations of the keywords
- phonetic_variants: array of common spelling variants

Input query: "{}"

Return STRICT JSON only, no prose.""".format(query)

        response = client.chat.completions.create(
            model="gpt-4o",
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


# ---------------------------------------------------------------------------
# Upload helpers (moved from app/main.py)
# ---------------------------------------------------------------------------

def _to_native(value):
    """Convert pandas/numpy scalars to plain JSON-serializable Python types."""
    if pd.isna(value):
        return None
    if hasattr(value, "item"):
        return value.item()
    return value


def _to_decimal(value) -> Decimal:
    try:
        return Decimal(convert_bangla_digits(value).strip())
    except Exception:
        return Decimal("0")


def _to_int(value) -> int:
    try:
        return int(float(convert_bangla_digits(value).strip()))
    except Exception:
        return 0


def _to_optional_decimal(value) -> Decimal | None:
    if value is None:
        return None
    number = parse_number(value)
    return Decimal(str(number)) if number is not None else None


def _record_failed(db, page_id, upload_job_id, prepared_row, original_row, stage, reason, model=None):
    """Insert one row into failed_products so admin can review / delete later.
    Never raises — logging failures should not kill the pipeline."""
    try:
        from app.repositories import failed_product_repo
        failed_product_repo.create(db, models.FailedProduct(
            page_id=page_id,
            upload_job_id=upload_job_id,
            product_name=str(prepared_row.get("product_name") or "").strip() or None,
            category=str(prepared_row.get("category") or "").strip() or None,
            raw_row={k: _to_native(v) for k, v in (original_row or {}).items()},
            stage=stage,
            reason=(reason or "")[:2000],
            llm_model_attempted=model,
        ))
    except Exception as exc:
        print(f"[FAILED_PRODUCT] could not record failure ({stage}): {exc}", flush=True)


def process_upload(job_id: uuid.UUID, customer_id, rows: list[dict], column_map: dict,
                   page_id=None):
    """Background task: normalize (gpt-4o) + embed (OpenAI) + store, in
    batches, then merge the per-category field schema. Runs in its own DB session.

    Per-row failure isolation (master plan G5/G6): if a batch enrichment call
    fails, we shrink to size 1 and retry each row; any row that still fails is
    routed to `failed_products` and the pipeline continues. Same for embeddings.
    """
    # Lazy imports to avoid circular dependency: ingest ← search ← intent ← ingest
    from app import intent
    from app.cost_logger import log_cost
    _upload_started_at = time.perf_counter()  # SYSTEM_LOG
    system_log("upload", stage="received", job_id=str(job_id), customer_id=str(customer_id),  # SYSTEM_LOG
               rows=len(rows), columns_mapped=list(column_map.keys()))
    db = SessionLocal()
    try:
        job = db.query(models.UploadJob).filter(models.UploadJob.id == job_id).first()
        job.status = "processing"
        if page_id is not None:
            job.page_id = page_id
        db.commit()

        # ONE DB call — fetch every product_name already stored for this customer.
        # Build a set for O(1) lookups, then filter the entire row list before
        # any LLM or embedding work happens.
        existing_names = {
            pname for (pname,) in
            db.query(models.Product.product_name)
            .filter(models.Product.customer_id == customer_id)
            .all()
        }
        new_rows = [
            r for r in rows
            if str(r.get(column_map["product_name"]) or "").strip() not in existing_names
        ]
        skipped = len(rows) - len(new_rows)
        system_log("upload", stage="skip_check", job_id=str(job_id),  # SYSTEM_LOG
                   total=len(rows), new=len(new_rows), skipped=skipped)

        if not new_rows:
            job.status = "done"
            job.error = f"skipped:{skipped}"
            db.commit()
            system_log("upload", stage="complete", job_id=str(job_id), result="success",  # SYSTEM_LOG
                       processed=0, total=len(rows), skipped=skipped,
                       total_ms=int((time.perf_counter() - _upload_started_at) * 1000))
            return

        # Prepare EVERY row up front so the token planner can size batches
        # dynamically instead of a fixed batch size.
        all_prepared = []
        for row in new_rows:
            attributes = {
                k: _to_native(v) for k, v in row.items()
                if k not in column_map.values() and pd.notna(v)
            }
            all_prepared.append({
                "product_name": _to_native(row.get(column_map["product_name"])),
                "category": _to_native(row.get(column_map["category"])),
                "price": _to_native(row.get(column_map["price"])),
                "stock": _to_native(row.get(column_map["stock"])),
                "description": _to_native(row.get(column_map["description"])),
                "post_link": _to_native(row.get(column_map["post_link"])),
                "attributes": attributes,
            })

        # Tiktoken pre-flight — plan enrichment batches with dynamic sizing.
        # Default max batch = 2 (master plan); shrinks to 1 if the pair would
        # bust the safe context cap. Rows too big even alone are flagged
        # oversized and routed to failed_products WITHOUT any LLM call — we
        # never spend tokens on a row we've pre-determined is going to fail.
        # The adaptive pipeline also has per-tier truncation guards inside the
        # normalizer/embedder so oversized rows within the safe cap still
        # normalize successfully via chunk-and-merge for heavy tier.
        from app.token_estimator import plan_enrichment_batches
        plans = plan_enrichment_batches(all_prepared)
        system_log("upload", stage="tiktoken_preflight_done", job_id=str(job_id),
                   batches_planned=len(plans),
                   oversized=sum(1 for p in plans if p.oversized),
                   total_projected_input=sum(p.projected_input_tokens for p in plans),
                   total_projected_output=sum(p.projected_output_tokens for p in plans),
                   total_projected_bdt=sum(p.projected_cost_bdt for p in plans))

        discount_col = column_map.get("discount_price")

        # -------- Adaptive pipeline: classify -> normalize -> embed --------
        # process_batch normalizes per-row (tier prompts differ) and embeds in
        # bulk (one OpenAI call for all products under the token budget).
        # Cost logging keeps the same per-batch estimate/actual pattern the
        # old pipeline used so admin dashboards still line up.
        from app.services.adaptive import pipeline as adaptive_pipeline
        from app.services.adaptive.normalizer import LLM_MODEL as NORMALIZER_MODEL
        from app.services.adaptive.embedder import EMBEDDING_MODEL as ADAPTIVE_EMBED_MODEL
        # gpt-4o-mini pricing (per 1M tokens). If OpenAI moves prices we update here.
        MINI_INPUT_USD_PER_M = 0.15
        MINI_OUTPUT_USD_PER_M = 0.60
        EMBED_SMALL_USD_PER_M = 0.02

        for batch_index, plan in enumerate(plans, start=1):
            # Oversized rows never hit the LLM — routed straight to failed_products.
            if plan.oversized:
                for i in plan.row_indices:
                    _record_failed(db, page_id, job_id, all_prepared[i], new_rows[i],
                                   stage="token_overflow", reason=plan.oversized_reason,
                                   model=NORMALIZER_MODEL)
                    job.failed = (job.failed or 0) + 1
                db.commit()
                system_log("upload", stage="batch_skipped_oversized", job_id=str(job_id),
                           batch=batch_index, rows=len(plan.row_indices))
                continue

            batch_prepared = [all_prepared[i] for i in plan.row_indices]
            batch_original = [new_rows[i] for i in plan.row_indices]

            log_cost(db, page_id=page_id, operation="adaptive_estimate",
                     model=NORMALIZER_MODEL,
                     cost_usd=plan.projected_cost_usd,
                     cost_bdt=plan.projected_cost_bdt,
                     tokens_input=plan.projected_input_tokens,
                     tokens_output=plan.projected_output_tokens,
                     endpoint="/upload/adaptive",
                     extra={"job_id": str(job_id), "batch": batch_index,
                            "rows": len(batch_prepared), "kind": "estimate"})

            try:
                processed = adaptive_pipeline.process_batch(batch_prepared)
            except Exception as batch_exc:
                system_log("upload", stage="adaptive_batch_failed", job_id=str(job_id),
                           batch=batch_index, error=str(batch_exc))
                for pr, orig in zip(batch_prepared, batch_original):
                    _record_failed(db, page_id, job_id, pr, orig,
                                   stage="adaptive_pipeline", reason=str(batch_exc),
                                   model=NORMALIZER_MODEL)
                    job.failed = (job.failed or 0) + 1
                db.commit()
                continue

            # Roll up token usage for cost logging.
            total_input = sum(p.llm_usage.get("input_tokens", 0) for p in processed)
            total_output = sum(p.llm_usage.get("output_tokens", 0) for p in processed)
            total_embed = sum(p.embed_tokens for p in processed)

            if total_input or total_output:
                normalize_usd = (
                    total_input * MINI_INPUT_USD_PER_M / 1_000_000
                    + total_output * MINI_OUTPUT_USD_PER_M / 1_000_000
                )
                log_cost(db, page_id=page_id, operation="adaptive_normalize",
                         model=NORMALIZER_MODEL, cost_usd=normalize_usd,
                         tokens_input=total_input, tokens_output=total_output,
                         endpoint="/upload/adaptive",
                         extra={"job_id": str(job_id), "batch": batch_index, "kind": "actual"})
            if total_embed:
                embed_usd = total_embed * EMBED_SMALL_USD_PER_M / 1_000_000
                log_cost(db, page_id=page_id, operation="adaptive_embed",
                         model=ADAPTIVE_EMBED_MODEL, cost_usd=embed_usd,
                         tokens_input=total_embed,
                         endpoint="/upload/adaptive",
                         extra={"job_id": str(job_id), "batch": batch_index, "kind": "actual"})
            system_log("adaptive_cost", stage="processed", job_id=str(job_id),
                       batch=batch_index, rows=len(processed),
                       normalize_input=total_input, normalize_output=total_output,
                       embed_tokens=total_embed)

            # -------- Storage gate (G6): per-row insert --------
            for pos, product_result in enumerate(processed):
                abs_i = plan.row_indices[pos]
                original_row = new_rows[abs_i]
                original = all_prepared[abs_i]

                if not product_result.is_savable():
                    _record_failed(db, page_id, job_id, original, original_row,
                                   stage="adaptive_vectors_missing",
                                   reason=f"tier={product_result.tier} status={product_result.status} "
                                          f"notes={product_result.notes[:3]}",
                                   model=NORMALIZER_MODEL)
                    job.failed = (job.failed or 0) + 1
                    continue

                pname = str(original["product_name"] or "").strip()
                category_name = str(original["category"] or "").strip()
                attributes = original["attributes"]
                discount_price = _to_optional_decimal(_to_native(original_row.get(discount_col))) if discount_col else None

                try:
                    db.add(models.Product(
                        customer_id=customer_id,
                        product_name=pname,
                        category=category_name,
                        price=_to_decimal(original["price"]),
                        discount_price=discount_price,
                        stock=_to_int(original["stock"]),
                        description=str(original["description"] or "").strip(),
                        post_link=str(original["post_link"] or "").strip(),
                        attributes=attributes,
                        # Adaptive multi-vector columns
                        normalization_tier=product_result.tier,
                        normalization_status=product_result.status,
                        normalization_notes=product_result.notes,
                        identity_text=product_result.identity_text,
                        semantic_text=product_result.semantic_text,
                        full_text=product_result.full_text,
                        vec_identity=product_result.vec_identity,
                        vec_semantic=product_result.vec_semantic,
                        vec_full=product_result.vec_full,
                        # Backward-compat: keep the legacy string columns filled so
                        # anything still reading search_text / enriched_metadata
                        # (fulltext Layer 2.5, admin views) keeps working. The old
                        # embedding column stays NULL — Section 6 moves search.py
                        # Layer 3 onto vec_semantic and drops the column.
                        search_text=product_result.semantic_text,
                        enriched_metadata=product_result.normalized_meta,
                        llm_model_used=NORMALIZER_MODEL,
                        embedding_model_used=ADAPTIVE_EMBED_MODEL,
                        version=0,
                    ))
                    db.commit()
                    job.processed = (job.processed or 0) + 1
                    db.commit()
                except Exception as store_exc:
                    db.rollback()
                    _record_failed(db, page_id, job_id, original, original_row,
                                   stage="storage", reason=str(store_exc))
                    job.failed = (job.failed or 0) + 1
                    db.commit()

        system_log("upload", stage="embed_and_insert_done", job_id=str(job_id),  # SYSTEM_LOG
                   processed=job.processed, total=job.total)
        system_log("upload", stage="catalog_summary_start", job_id=str(job_id))  # SYSTEM_LOG
        intent.generate_catalog_summary(db, customer_id)
        job.status = "done"
        db.commit()
        system_log("upload", stage="complete", job_id=str(job_id), result="success",  # SYSTEM_LOG
                   processed=job.processed, total=job.total,
                   total_ms=int((time.perf_counter() - _upload_started_at) * 1000))
    except Exception as e:
        db.rollback()
        job = db.query(models.UploadJob).filter(models.UploadJob.id == job_id).first()
        if job:
            job.status = "failed"
            job.error = str(e)
            db.commit()
        print(f"[UPLOAD ERROR] job={job_id} {e}", flush=True)
        system_log("upload", stage="complete", job_id=str(job_id), result="fail", error=str(e),  # SYSTEM_LOG
                   total_ms=int((time.perf_counter() - _upload_started_at) * 1000))
    finally:
        db.close()
