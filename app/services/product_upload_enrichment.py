"""Product enrichment via LLM + embeddings after admin approval.

Sparse input → Normalize (LLM) → Embed (OpenAI) → Create Product row

Cost tracking:
- ESTIMATED: set at submission time (token estimator)
- ACTUAL: captured from LLM/embedding responses after enrichment
- Both logged to cost_logs table for audit trail
- Admin can see costs; page owners cannot

Supports: job_id for SSE progress tracking
"""
import json
import logging
import os
import uuid
from decimal import Decimal
from openai import OpenAI
from sqlalchemy.orm import Session
from app import models
from app.repositories import product_upload_repo
from app.cost_logger import log_cost
from app.services.cost_calculator import calculate_actual_costs

logger = logging.getLogger(__name__)

api_key = os.getenv("OPEN_AI_API_KEY")
if not api_key:
    raise RuntimeError("OPEN_AI_API_KEY environment variable not set")

client = OpenAI(api_key=api_key)


def enrich_product_upload(db: Session, upload_id, job_id: uuid.UUID = None) -> models.Product | None:
    """Enrich a product upload: normalize + embed + create Product row.

    Logs all costs to cost_logs. Admin can see costs; page owners cannot.

    Args:
        db: Database session
        upload_id: ProductUpload ID to enrich
        job_id: Optional JobTracker ID for progress updates via SSE

    Returns created Product or None if failed.
    """
    print(f"[ENRICH] Starting enrichment for upload {upload_id}", flush=True)
    logger.info(f"[ENRICH] Starting enrichment for upload {upload_id}")
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        logger.error(f"Upload {upload_id} not found")
        return None

    if upload.approval_status != "approved":
        logger.error(f"Upload {upload_id} not approved")
        return None

    total_cost_usd = Decimal("0")
    total_cost_bdt = Decimal("0")
    total_input_tokens = 0
    total_output_tokens = 0
    total_embedding_tokens = 0

    try:
        # Helper to update job progress
        def _update_progress(status_msg: str):
            if job_id:
                from app.services import job_tracker_service
                job_tracker_service.update_item_status(db, job_id, str(upload_id), "processing", status_msg)

        # Mark as processing
        print(f"[ENRICH] Marking {upload_id} as processing", flush=True)
        product_upload_repo.update_enrichment_status(db, upload_id, "processing")
        _update_progress("⏳ LLM normalization in progress...")

        # Step 1: NORMALIZE via LLM
        print(f"[ENRICH] Starting LLM normalization for {upload_id}", flush=True)
        enriched_metadata, llm_cost_usd, llm_cost_bdt, llm_input_tokens, llm_output_tokens = _normalize(db, upload)
        print(f"[ENRICH] LLM normalization complete for {upload_id}", flush=True)
        total_cost_usd += llm_cost_usd
        total_cost_bdt += llm_cost_bdt
        total_input_tokens += llm_input_tokens
        total_output_tokens += llm_output_tokens
        logger.info(f"[ENRICH] Normalized upload {upload_id}: cost ${llm_cost_usd} USD | {llm_input_tokens} input tokens")
        _update_progress("📊 Generating embeddings...")

        # Step 2: EMBED via OpenAI (3 embeddings)
        vec_identity, emb1_cost_usd, emb1_cost_bdt, emb1_tokens = _embed_text(db, upload, f"{upload.product_name} {upload.category}")
        vec_semantic, emb2_cost_usd, emb2_cost_bdt, emb2_tokens = _embed_text(db, upload,
            f"{upload.description}. " +
            f"Synonyms: {', '.join(enriched_metadata.get('synonyms_en', []))}. " +
            f"Use cases: {', '.join(enriched_metadata.get('use_cases', []))}"
        )
        vec_full, emb3_cost_usd, emb3_cost_bdt, emb3_tokens = _embed_text(db, upload,
            f"{upload.product_name} {upload.category} {upload.description} " +
            json.dumps(enriched_metadata, ensure_ascii=False)
        )
        total_cost_usd += emb1_cost_usd + emb2_cost_usd + emb3_cost_usd
        total_cost_bdt += emb1_cost_bdt + emb2_cost_bdt + emb3_cost_bdt
        total_embedding_tokens += emb1_tokens + emb2_tokens + emb3_tokens
        logger.info(f"[ENRICH] Generated 3 embeddings for upload {upload_id}: cost ${total_cost_usd} USD total")
        _update_progress("💾 Saving enrichment data...")

        # Step 3: SAVE enrichment results with ACTUAL costs and tokens
        product_upload_repo.save_enrichment(
            db,
            upload_id,
            enriched_metadata,
            vec_identity,
            vec_semantic,
            vec_full,
            actual_tokens_input=total_input_tokens,
            actual_tokens_output=total_output_tokens,
            actual_cost_usd=float(total_cost_usd),
            actual_cost_bdt=float(total_cost_bdt)
        )
        _update_progress("🎯 Creating product record...")

        # Step 4: CREATE Product row with costs
        product = models.Product(
            page_id=upload.page_id,
            product_name=upload.product_name,
            category=upload.category,
            price=upload.price,
            discount_price=upload.discount_price,
            stock=upload.stock,
            description=upload.description,
            post_link=upload.post_link,
            attributes=upload.attributes or {},
            enriched_metadata=enriched_metadata,
            normalization_tier="normal",
            normalization_status="ok",
            normalization_notes=[],
            vec_identity=vec_identity,
            vec_semantic=vec_semantic,
            vec_full=vec_full,
            llm_model_used="gpt-4o-mini",
            embedding_model_used="text-embedding-3-small",
            cost_usd=total_cost_usd,
            cost_bdt=total_cost_bdt
        )
        db.add(product)
        upload.final_product_id = product.id
        upload.submission_status = "live"
        db.commit()
        logger.info(f"[ENRICH] Created product {product.id} from upload {upload_id}. Total cost: ${total_cost_usd} USD / {total_cost_bdt} BDT")
        _update_progress("✅ Enrichment complete & live!")

        # Regenerate catalog summary so "what do you sell?" answers stay current
        try:
            from app.services import intent as intent_svc
            intent_svc.generate_catalog_summary(db, upload.page_id)
            logger.info(f"[ENRICH] Catalog summary regenerated for page {upload.page_id}")
        except Exception as cs_err:
            logger.warning(f"[ENRICH] Catalog summary regeneration failed (non-fatal): {cs_err}")

        return product

    except Exception as e:
        logger.error(f"[ENRICH] Failed to enrich upload {upload_id}: {e}")
        product_upload_repo.update_enrichment_status(db, upload_id, "failed")
        return None


def _normalize(db: Session, upload: models.ProductUpload) -> tuple[dict, Decimal, Decimal, int, int]:
    """Use LLM to normalize product data: add synonyms, use cases, keywords.

    Input: sparse product_name, category, description
    Output: (enriched_metadata, cost_usd, cost_bdt, input_tokens, output_tokens)
    """
    prompt = f"""
Enrich this product data with multilingual synonyms and use cases.

Product: {upload.product_name}
Category: {upload.category}
Description: {upload.description}

Generate JSON output:
{{
  "synonyms_bangla": ["নাম1", "নাম2"],
  "synonyms_english": ["name1", "name2"],
  "synonyms_banglish": ["name_banglish1", "name_banglish2"],
  "use_cases": ["use1", "use2"],
  "keywords": ["keyword1", "keyword2"],
  "material": "material if applicable",
  "season": "applicable season"
}}
"""

    print(f"[NORMALIZE] Calling OpenAI for normalization...", flush=True)
    logger.info(f"[NORMALIZE] Calling OpenAI for normalization")

    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            response_format={"type": "json_object"},
            messages=[
                {
                    "role": "system",
                    "content": "You are a product enrichment AI. Generate multilingual product metadata in valid JSON."
                },
                {
                    "role": "user",
                    "content": prompt
                }
            ],
            max_tokens=300,
            temperature=0.3,
            timeout=30
        )
        print(f"[NORMALIZE] OpenAI response received", flush=True)
    except Exception as e:
        print(f"[NORMALIZE ERROR] OpenAI call failed: {type(e).__name__}: {str(e)}", flush=True)
        logger.error(f"[NORMALIZE ERROR] OpenAI call failed: {type(e).__name__}: {str(e)}")
        raise

    # Calculate cost (gpt-4o-mini pricing: $0.15 per 1M input, $0.60 per 1M output)
    input_tokens = response.usage.prompt_tokens
    output_tokens = response.usage.completion_tokens
    cost_usd, cost_bdt = calculate_actual_costs(input_tokens, output_tokens, 0)  # 0 embedding tokens

    # Log cost
    log_cost(
        db=db,
        page_id=upload.page_id,
        operation="product_enrich_normalize",
        model="gpt-4o-mini",
        tokens_input=input_tokens,
        tokens_output=output_tokens,
        cost_usd=float(cost_usd),
        cost_bdt=float(cost_bdt)
    )

    # Parse JSON response
    try:
        content = response.choices[0].message.content
        metadata = json.loads(content)
        return metadata, cost_usd, cost_bdt, input_tokens, output_tokens
    except (json.JSONDecodeError, AttributeError, IndexError) as e:
        logger.error(f"Failed to parse LLM response: {e}")
        # Return minimal enrichment if LLM fails
        return {
            "synonyms_english": [upload.product_name],
            "synonyms_bangla": [],
            "synonyms_banglish": [],
            "use_cases": [],
            "keywords": []
        }, cost_usd, cost_bdt, input_tokens, output_tokens


def _embed_text(db: Session, upload: models.ProductUpload, text: str) -> tuple[list, Decimal, Decimal, int]:
    """Generate 1536-dim embedding via OpenAI text-embedding-3-small.

    Returns: (embedding_vector, cost_usd, cost_bdt, tokens_used)
    """
    response = client.embeddings.create(
        model="text-embedding-3-small",
        input=text,
        dimensions=1536
    )

    # Calculate cost (text-embedding-3-small: $0.02 per 1M tokens)
    tokens = response.usage.prompt_tokens
    cost_usd, cost_bdt = calculate_actual_costs(0, 0, tokens)  # 0 LLM tokens, all embedding tokens

    # Log cost
    log_cost(
        db=db,
        page_id=upload.page_id,
        operation="product_embed_vector",
        model="text-embedding-3-small",
        tokens_input=tokens,
        tokens_output=0,
        cost_usd=float(cost_usd),
        cost_bdt=float(cost_bdt)
    )

    return response.data[0].embedding, cost_usd, cost_bdt, tokens
