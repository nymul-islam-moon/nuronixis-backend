"""Product enrichment via LLM + embeddings after admin approval.

Flow: approve → normalize (LLM) → embed (OpenAI) → create Product row → delete ProductUpload row
On failure: mark ProductUpload as processing_failed + log to failed_products (admin only)
"""
import json
import logging
import os
import uuid
from decimal import Decimal
from app.integrations.openai_client import get_client
from sqlalchemy.orm import Session
from app import models
from app.modules.catalog.repositories import product_upload_repo, failed_product_repo, product_repo
from app.shared.cost_logger import log_cost
from app.modules.catalog.services.cost_calculator import calculate_actual_costs

logger = logging.getLogger(__name__)

api_key = os.getenv("OPEN_AI_API_KEY")
if not api_key:
    raise RuntimeError("OPEN_AI_API_KEY environment variable not set")

client = get_client()


def enrich_product_upload(db: Session, upload_id, job_id: uuid.UUID = None) -> models.Product | None:
    """Enrich a product upload: normalize → embed → create Product row → delete upload row.

    On success: ProductUpload row is deleted. Product lives in products table only.
    On failure: ProductUpload row stays with submission_status=processing_failed.
                FailedProduct row created for admin visibility with technical details.
    """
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

    # Snapshot product data before any DB changes (used in except block if upload row is gone)
    product_name = upload.product_name
    category = upload.category
    page_id = upload.page_id

    def _update_progress(status_msg: str):
        if job_id:
            from app.modules.catalog.services import job_tracker_service
            job_tracker_service.update_item_status(db, job_id, str(upload_id), "processing", status_msg)

    try:
        # S6 slot-cap pre-check — fail fast BEFORE spending any LLM/embedding
        # budget when the page has no free product slot AND this isn't an
        # update to an already-live product with the same name.
        from app.modules.billing.services import page_account_service
        pre_existing = product_repo.get_by_name_for_page(db, upload.page_id, upload.product_name)
        if pre_existing is None:
            ok_slot, _remaining, purchased = page_account_service.product_slots_available(db, upload.page_id, 1)
            if not ok_slot:
                logger.error(
                    f"[ENRICH] Slot cap exceeded for page {upload.page_id}: "
                    f"purchased={purchased}, no free slot for upload {upload_id}"
                )
                failed_product_repo.create(
                    db, page_id=upload.page_id, upload_id=upload_id,
                    product_name=product_name, category=category,
                    stage="slot_cap",
                    reason=(
                        f"Product slot cap reached ({purchased} slot(s) purchased, "
                        "all in use). Delete a live product or upgrade the plan."
                    ),
                    error_type="permanent",
                )
                product_upload_repo.mark_processing_failed(db, upload_id)
                return None

        product_upload_repo.update_enrichment_status(db, upload_id, "processing")
        _update_progress("LLM normalization in progress...")

        # Step 1: Normalize via LLM
        enriched_metadata, llm_cost_usd, llm_cost_bdt, llm_input_tokens, llm_output_tokens = _normalize(db, upload)
        total_cost_usd += llm_cost_usd
        total_cost_bdt += llm_cost_bdt
        total_input_tokens += llm_input_tokens
        total_output_tokens += llm_output_tokens
        logger.info(f"[ENRICH] Normalized {upload_id}")
        _update_progress("Generating embeddings...")

        # Step 2: Build the three source texts, then embed each.
        # Persisting the text (not just the vector) is required for the search
        # cascade — Layer 1.5 keyword ILIKE and Layer 2.5 to_tsvector both
        # read semantic_text, and the admin re-embed path reads all three.
        identity_text = f"{upload.product_name} {upload.category or ''}".strip()
        semantic_text = (
            f"{upload.description or ''}. "
            f"Synonyms: {', '.join(enriched_metadata.get('synonyms_en', []))}. "
            f"Use cases: {', '.join(enriched_metadata.get('use_cases', []))}"
        )
        full_text = (
            f"{upload.product_name} {upload.category or ''} {upload.description or ''} "
            + json.dumps(enriched_metadata, ensure_ascii=False)
        )

        vec_identity, emb1_cost_usd, emb1_cost_bdt, emb1_tokens = _embed_text(db, upload, identity_text)
        vec_semantic, emb2_cost_usd, emb2_cost_bdt, emb2_tokens = _embed_text(db, upload, semantic_text)
        vec_full, emb3_cost_usd, emb3_cost_bdt, emb3_tokens = _embed_text(db, upload, full_text)
        total_cost_usd += emb1_cost_usd + emb2_cost_usd + emb3_cost_usd
        total_cost_bdt += emb1_cost_bdt + emb2_cost_bdt + emb3_cost_bdt
        total_embedding_tokens += emb1_tokens + emb2_tokens + emb3_tokens
        logger.info(f"[ENRICH] Embeddings generated for {upload_id}")
        _update_progress("Creating product record...")

        # Step 3: Create or update Product row — vectors go directly here, never to product_uploads.
        # Idempotent against uq_products_page_product_name: if a Product with the same
        # (page_id, product_name) already exists, treat this enrichment as a re-approval and
        # UPDATE the existing row in place (keeps id + downstream FK references intact,
        # bumps version). Prevents psycopg2 UniqueViolation on approve-then-reapprove flows.
        existing = product_repo.get_by_name_for_page(db, upload.page_id, upload.product_name)
        if existing is not None:
            existing.category = upload.category
            existing.price = upload.price
            existing.discount_price = upload.discount_price
            existing.stock = upload.stock
            existing.description = upload.description
            existing.post_link = upload.post_link
            existing.attributes = upload.attributes or {}
            existing.enriched_metadata = enriched_metadata
            existing.normalization_tier = "normal"
            existing.normalization_status = "ok"
            existing.normalization_notes = []
            existing.identity_text = identity_text
            existing.semantic_text = semantic_text
            existing.full_text = full_text
            existing.vec_identity = vec_identity
            existing.vec_semantic = vec_semantic
            existing.vec_full = vec_full
            existing.llm_model_used = "gpt-4o-mini"
            existing.embedding_model_used = "text-embedding-3-small"
            existing.cost_usd = total_cost_usd
            existing.cost_bdt = total_cost_bdt
            existing.version = (existing.version or 0) + 1
            product = existing
            logger.info(f"[ENRICH] Product {product.id} already existed — updated in place (v{product.version})")
        else:
            # S6 slot-cap race guard — atomically consume a slot; if another
            # concurrent enrichment took the last one after our pre-check
            # passed, back out cleanly instead of hitting the DB and leaking a
            # slot count off.
            slot_acc = page_account_service.consume_product_slot(db, upload.page_id)
            if slot_acc is None:
                logger.error(
                    f"[ENRICH] Slot cap reached mid-enrichment for page {upload.page_id} "
                    f"(upload {upload_id}) — aborting insert after LLM/embed spend"
                )
                failed_product_repo.create(
                    db, page_id=upload.page_id, upload_id=upload_id,
                    product_name=product_name, category=category,
                    stage="slot_cap",
                    reason="Slot cap consumed by another concurrent upload. Delete a live product or upgrade the plan.",
                    error_type="permanent",
                )
                product_upload_repo.mark_processing_failed(db, upload_id)
                return None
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
                identity_text=identity_text,
                semantic_text=semantic_text,
                full_text=full_text,
                vec_identity=vec_identity,
                vec_semantic=vec_semantic,
                vec_full=vec_full,
                llm_model_used="gpt-4o-mini",
                embedding_model_used="text-embedding-3-small",
                cost_usd=total_cost_usd,
                cost_bdt=total_cost_bdt
            )
            db.add(product)
        db.flush()  # get product.id before deleting the upload row

        # Step 4: Save actual costs then delete the upload row — product is the single source of truth
        product_upload_repo.save_actual_costs(
            db, upload_id,
            actual_tokens_input=total_input_tokens,
            actual_tokens_output=total_output_tokens,
            actual_cost_usd=float(total_cost_usd),
            actual_cost_bdt=float(total_cost_bdt)
        )
        db.commit()

        product_upload_repo.delete(db, upload_id)
        logger.info(f"[ENRICH] Product {product.id} created. Upload {upload_id} deleted.")
        _update_progress("Done!")

        return product

    except Exception as e:
        logger.error(f"[ENRICH] Failed for upload {upload_id}: {e}")
        db.rollback()

        # Mark the upload row so page owner sees it as "not published"
        product_upload_repo.mark_processing_failed(db, upload_id)

        # Log full technical details for admin only
        failed_product_repo.create(
            db,
            page_id=page_id,
            upload_id=upload_id,
            product_name=product_name,
            category=category,
            stage="enrichment",
            reason=str(e),
            error_type="transient",
            error_details={"exception": type(e).__name__, "message": str(e)},
            upload_job_id=job_id,
        )

        if job_id:
            from app.modules.catalog.services import job_tracker_service
            job_tracker_service.update_item_status(db, job_id, str(upload_id), "failed", str(e))

        return None


def _normalize(db: Session, upload: models.ProductUpload) -> tuple[dict, Decimal, Decimal, int, int]:
    prompt = f"""Enrich this product data with multilingual synonyms and use cases.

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
}}"""

    response = client.chat.completions.create(
        model="gpt-4o-mini",
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": "You are a product enrichment AI. Generate multilingual product metadata in valid JSON."},
            {"role": "user", "content": prompt}
        ],
        max_tokens=300,
        temperature=0.3,
        timeout=30
    )

    input_tokens = response.usage.prompt_tokens
    output_tokens = response.usage.completion_tokens
    cost_usd, cost_bdt = calculate_actual_costs(input_tokens, output_tokens, 0)

    log_cost(db=db, page_id=upload.page_id, operation="product_enrich_normalize",
             model="gpt-4o-mini", tokens_input=input_tokens, tokens_output=output_tokens,
             cost_usd=float(cost_usd), cost_bdt=float(cost_bdt))

    try:
        metadata = json.loads(response.choices[0].message.content)
        return metadata, cost_usd, cost_bdt, input_tokens, output_tokens
    except (json.JSONDecodeError, AttributeError, IndexError):
        return {
            "synonyms_english": [upload.product_name],
            "synonyms_bangla": [], "synonyms_banglish": [],
            "use_cases": [], "keywords": []
        }, cost_usd, cost_bdt, input_tokens, output_tokens


def _embed_text(db: Session, upload: models.ProductUpload, text: str) -> tuple[list, Decimal, Decimal, int]:
    response = client.embeddings.create(
        model="text-embedding-3-small",
        input=text,
        dimensions=1536
    )

    tokens = response.usage.prompt_tokens
    cost_usd, cost_bdt = calculate_actual_costs(0, 0, tokens)

    log_cost(db=db, page_id=upload.page_id, operation="product_embed_vector",
             model="text-embedding-3-small", tokens_input=tokens, tokens_output=0,
             cost_usd=float(cost_usd), cost_bdt=float(cost_bdt))

    return response.data[0].embedding, cost_usd, cost_bdt, tokens
