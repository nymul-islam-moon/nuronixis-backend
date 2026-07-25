"""Product Upload Service - Encapsulates the product ingest pipeline.

Handles:
- CSV validation
- Batch normalization (Azure GPT-4o)
- Semantic enrichment (PAID OpenAI GPT-4o)
- Embedding generation (OpenAI)
- Database storage

Used by both customer and admin endpoints.
"""

import io
import pandas as pd
from sqlalchemy.orm import Session
from typing import Optional, Dict, Any, List, Tuple
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from app import models, ingest
from app.services.base_service import BaseService


NORMALIZE_BATCH_SIZE = 15
REQUIRED_PRODUCT_COLUMNS = ["product_name", "category", "price", "stock", "description", "post_link"]


def _to_native(value):
    """Convert pandas value to native Python type."""
    if pd.isna(value):
        return None
    if isinstance(value, (pd.Timestamp, datetime)):
        return str(value)
    return value


def _to_decimal(value) -> Decimal:
    """Parse value as Decimal (never trust LLM for numerals)."""
    text = str(_to_native(value) or "").strip()
    if not text:
        return Decimal("0")
    try:
        return Decimal(text)
    except:
        return Decimal("0")


def _to_int(value) -> int:
    """Parse value as integer (never trust LLM for numerals)."""
    text = str(_to_native(value) or "").strip()
    if not text:
        return 0
    try:
        return int(float(text))
    except:
        return 0


def _to_optional_decimal(value) -> Optional[Decimal]:
    """Parse value as optional Decimal."""
    if value is None:
        return None
    d = _to_decimal(value)
    return d if d != 0 else None


class ProductUploadService(BaseService):
    """Encapsulates complete product upload pipeline.

    Reused by:
    - Customer upload: POST /api/products/upload
    - Admin upload: POST /authorize/products/upload
    """

    def validate_upload(self, df: pd.DataFrame) -> Dict[str, Any]:
        """Validate CSV structure and content BEFORE any LLM work.

        Args:
            df: DataFrame from CSV file

        Returns:
            {
                "valid": bool,
                "total_rows": int,
                "invalid_row_count": int,
                "errors": [{"row": int, "product_name": str, "issues": [str]}]
            }
        """
        self.log_info(f"Validating CSV with {len(df)} rows")

        # Use existing validation from ingest module
        validation = ingest.validate_rows(df)

        if not validation["valid"]:
            self.log_warning(f"Validation failed: {validation['invalid_row_count']} errors")
        else:
            self.log_info(f"CSV validation passed: {validation['total_rows']} products")

        return validation

    def create_upload_job(self, customer_id: UUID, total_rows: int) -> models.UploadJob:
        """Create new UploadJob record for tracking.

        Args:
            customer_id: UUID of business customer (or ADMIN_TEST_CUSTOMER_ID)
            total_rows: Total products in CSV

        Returns:
            Created UploadJob object
        """
        job = models.UploadJob(
            customer_id=customer_id,
            status="pending",
            total=total_rows,
            processed=0
        )
        self.db.add(job)
        self.db.commit()
        self.db.refresh(job)

        self.log_info(f"Created upload job", extra={"job_id": job.id, "total": total_rows})
        return job

    async def process_upload_async(
        self,
        job_id: UUID,
        customer_id: UUID,
        rows: List[Dict[str, Any]],
        column_map: Dict[str, str],
        is_admin_test: bool = False
    ) -> None:
        """Background task: normalize → enrich → embed → store.

        This is the main pipeline. Called via background_tasks.add_task().

        Args:
            job_id: Upload job ID for tracking
            customer_id: Business customer UUID
            rows: List of row dicts from CSV
            column_map: Mapping of {lowercase_column_name: actual_column_name}
            is_admin_test: Flag test products for isolation

        Note:
            Runs in background; exceptions are logged but not raised to caller.
            If any step fails, entire batch is rolled back.
        """
        db = Session()  # New session for background task
        try:
            job = db.query(models.UploadJob).filter(models.UploadJob.id == job_id).first()
            job.status = "processing"
            db.commit()

            self.log_info(f"Starting upload processing", extra={"job_id": job_id, "rows": len(rows)})

            category_fields = {}

            # Process in batches
            for start in range(0, len(rows), NORMALIZE_BATCH_SIZE):
                batch = rows[start:start + NORMALIZE_BATCH_SIZE]
                batch_num = (start // NORMALIZE_BATCH_SIZE) + 1
                total_batches = (len(rows) + NORMALIZE_BATCH_SIZE - 1) // NORMALIZE_BATCH_SIZE

                self.log_info(f"Processing batch {batch_num}/{total_batches}")

                # Step 1: Prepare rows (extract from CSV)
                prepared = [self._prepare_row(row, column_map) for row in batch]

                # Step 2: Normalize with Azure GPT-4o (typo fixes, search_text)
                normalized = ingest.normalize_batch(prepared)

                # Step 3: Enrich with PAID OpenAI GPT-4o (synonyms, translations)
                enriched = ingest.enrich_batch(normalized)

                # Step 4: Create combined search text (bilingual, enriched)
                search_texts = [ingest.create_combined_search_text(e) for e in enriched]

                # Step 5: Generate embeddings (OpenAI text-embedding-3-large)
                embeddings = ingest.embed_texts(search_texts)

                # Step 6: Store products in database
                self._store_products(
                    db,
                    customer_id,
                    batch,
                    prepared,
                    enriched,
                    embeddings,
                    column_map,
                    is_admin_test
                )

                # Update progress
                job = db.query(models.UploadJob).filter(models.UploadJob.id == job_id).first()
                job.processed = min(job.processed + len(batch), job.total)
                db.commit()

            # Merge schema (unless admin test)
            if not is_admin_test:
                self._merge_product_schema(db, customer_id, category_fields)

            # Mark complete
            job = db.query(models.UploadJob).filter(models.UploadJob.id == job_id).first()
            job.status = "done"
            db.commit()

            self.log_info(f"Upload complete", extra={"job_id": job_id, "products": len(rows)})

        except Exception as e:
            db.rollback()
            job = db.query(models.UploadJob).filter(models.UploadJob.id == job_id).first()
            if job:
                job.status = "failed"
                job.error = str(e)
                db.commit()
            self.log_error(f"Upload failed", exc=e, extra={"job_id": job_id})

        finally:
            db.close()

    def get_upload_status(self, job_id: UUID, customer_id: UUID) -> Dict[str, Any]:
        """Get current upload job status.

        Args:
            job_id: Upload job ID
            customer_id: Customer UUID (for access control)

        Returns:
            {
                "id": int,
                "status": "pending" | "processing" | "done" | "failed",
                "total": int,
                "processed": int,
                "error": str | None
            }
        """
        job = self.db.query(models.UploadJob).filter(
            models.UploadJob.id == job_id,
            models.UploadJob.customer_id == customer_id
        ).first()

        if not job:
            self.log_warning(f"Upload job not found", extra={"job_id": job_id})
            return None

        return {
            "id": job.id,
            "status": job.status,
            "total": job.total,
            "processed": job.processed,
            "error": job.error
        }

    # ========== PRIVATE HELPER METHODS ==========

    def _prepare_row(self, row: Dict[str, Any], column_map: Dict[str, str]) -> Dict[str, Any]:
        """Prepare CSV row for processing.

        Extracts fields using column_map, computes attributes from extras.
        """
        attributes = {
            k: _to_native(v) for k, v in row.items()
            if k not in column_map.values() and pd.notna(v)
        }

        return {
            "product_name": _to_native(row.get(column_map.get("product_name"))),
            "category": _to_native(row.get(column_map.get("category"))),
            "price": _to_native(row.get(column_map.get("price"))),
            "stock": _to_native(row.get(column_map.get("stock"))),
            "description": _to_native(row.get(column_map.get("description"))),
            "post_link": _to_native(row.get(column_map.get("post_link"))),
            "attributes": attributes,
        }

    def _store_products(
        self,
        db: Session,
        customer_id: UUID,
        batch: List[Dict],
        prepared: List[Dict],
        enriched: List[Dict],
        embeddings: List[List[float]],
        column_map: Dict[str, str],
        is_admin_test: bool = False
    ) -> None:
        """Store batch of products in database.

        Critical: Original values (product_name, category, price, stock) NEVER
        modified by LLM. Only LLM output used: search_text, enriched_metadata.
        """
        discount_col = column_map.get("discount_price")

        for original_row, original, n, vector in zip(batch, prepared, enriched, embeddings):
            category_name = str(original["category"] or "").strip()
            attributes = original["attributes"]
            discount_price = (
                _to_optional_decimal(_to_native(original_row.get(discount_col)))
                if discount_col else None
            )
            enriched_metadata = n.get("enriched_metadata") or {}

            product = models.Product(
                customer_id=customer_id,
                # ORIGINAL VALUES (never LLM-modified)
                product_name=str(original["product_name"] or "").strip(),
                category=category_name,
                price=_to_decimal(original["price"]),
                discount_price=discount_price,
                stock=_to_int(original["stock"]),
                description=str(original["description"] or "").strip(),
                post_link=str(original["post_link"] or "").strip(),
                # LLM OUTPUTS (for search, not catalog)
                search_text=n.get("search_text") or "",
                embedding=vector,
                enriched_metadata=enriched_metadata,
                attributes=attributes,
                # ADMIN TEST FLAG (for isolation)
                is_admin_test=is_admin_test,
            )
            db.add(product)

        db.commit()
        self.log_info(f"Stored {len(batch)} products")

    def _merge_product_schema(
        self,
        db: Session,
        customer_id: UUID,
        category_fields: Dict[str, List[str]]
    ) -> None:
        """Merge new categories into customer's ProductSchema.

        Note: Admin test products skip schema merge.
        """
        # Not fully implemented here; existing code handles this
        # Placeholder for schema merging logic
        pass
