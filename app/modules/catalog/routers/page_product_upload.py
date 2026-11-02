"""Product upload workflow for page owners (page login).

Products go directly into the products table as review_status='pending'.
Status flow: pending → submitted → processing → live / rejected / failed

1. Page owner uploads one-by-one or via CSV (product lands as pending)
2. Page owner sends for review (pending → submitted)
3. Admin approves → enrichment runs (processing) → live
4. Admin rejects → rejected (page owner can fix and re-request)
5. Enrichment failure → failed (admin can retry; page owner can edit and resubmit)
"""
import uuid
import io
import csv
import logging
from collections import Counter
from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, BackgroundTasks, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.core.database import get_db, SessionLocal
from app.core.auth import get_current_page
from app import models
from app.modules.catalog.services import job_tracker_service
from app.modules.catalog.services.product_upload_validation import validate_product_upload
from app.core.api_response import ok
from pydantic import BaseModel
from typing import Optional
from decimal import Decimal
from app.constants import ReviewStatus

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/page/uploads", tags=["page-uploads"])

# Columns a CSV must have; a file without one of them can't import a single row.
_CSV_REQUIRED_COLUMNS = ("product_name", "post_link", "stock")
_MAX_REJECTED_RETURNED = 100


def _duplicate_name_error(existing: models.Product) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f'You already have a product named "{existing.product_name}" (status: {existing.review_status}). '
            f"Edit that product, or use a different name."
        ),
    )


def _clean_reason(message: str) -> str:
    return message.replace("❌", "").strip()


def _log_kind(reason: str) -> str:
    # Reasons that embed a product name / row number are grouped for the log.
    if reason.startswith("A product named"):
        return "Product name already exists on this page"
    if reason.startswith("Duplicate of row"):
        return "Duplicate product name inside the file"
    return reason


def _top_reasons(reasons: list[str], n: int = 3) -> str:
    return "; ".join(f"{text} (x{count})" for text, count in Counter(_log_kind(r) for r in reasons).most_common(n))


class VariantIn(BaseModel):
    attrs: dict[str, str]          # {attribute key: the value the owner typed}
    price: Optional[float] = None
    discount_price: Optional[float] = None
    stock: Optional[int] = None


class ProductCreate(BaseModel):
    """product_name is the base name when `variants` is given: each variant becomes its own row."""
    product_name: str
    post_link: str
    category: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = None
    discount_price: Optional[float] = None
    stock: Optional[int] = None
    variants: Optional[list[VariantIn]] = None
    variant_attrs: Optional[dict[str, str]] = None      # edit only: change one variant's values


class ProductUploadResponse(BaseModel):
    id: uuid.UUID
    page_id: uuid.UUID
    product_name: str
    category: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = None
    discount_price: Optional[float] = None
    stock: Optional[int] = None
    post_link: str
    review_status: str
    rejection_reason: Optional[str] = None
    created_at: str
    updated_at: str

    model_config = {"from_attributes": True}

    def model_post_init(self, __context):
        if hasattr(self, "created_at") and not isinstance(self.created_at, str):
            object.__setattr__(self, "created_at", str(self.created_at))
        if hasattr(self, "updated_at") and not isinstance(self.updated_at, str):
            object.__setattr__(self, "updated_at", str(self.updated_at))


def _serialize(product: models.Product, code: int | None = None) -> dict:
    return {
        "id": str(product.id),
        "page_id": str(product.page_id),
        "product_name": product.product_name,
        "base_name": product.base_name or product.product_name,
        "group_key": product.group_key,
        "variant_attrs": product.variant_attrs or {},
        "code": code,
        "category": product.category,
        "description": product.description,
        "price": float(product.price) if product.price is not None else None,
        "discount_price": float(product.discount_price) if product.discount_price is not None else None,
        "stock": product.stock,
        "post_link": product.post_link,
        "review_status": product.review_status,
        "rejection_reason": product.rejection_reason,
        "created_at": str(product.created_at),
        "updated_at": str(product.updated_at),
    }


def _count_occupied_slots(db: Session, page_id: uuid.UUID) -> int:
    """Products that occupy a plan slot (same rule as the subscription page)."""
    from app.modules.catalog.services import product_service
    return product_service.count_slot_occupying_products(db, page_id)


@router.post("")
def create_product(data: ProductCreate,
                   page: models.Page = Depends(get_current_page),
                   db: Session = Depends(get_db)):
    """Upload a product, or a product with several variants. Every row lands as review_status='pending'.

    Field lengths + total LLM-input-token budget are enforced here, at
    creation time — not just at submit-for-review — so an oversized product
    can never even land in the database (Phase 2, subscription cost fix:
    this was previously only checked at submit-for-review, so create/edit
    let unbounded text straight through).

    Plan slot cap: a product group takes one slot, however many variants it has.
    """
    from app.modules.catalog.services import product_service, variant_service

    base = data.product_name.strip()
    key = variant_service.group_key(base)
    if data.variants:
        rows_in = variant_service.plan_variants(db, base, [v.model_dump() for v in data.variants])
    else:
        rows_in = [{"name": base, "attrs": {}, "price": data.price,
                    "discount_price": data.discount_price, "stock": data.stock}]

    for r in rows_in:
        is_valid, errors = validate_product_upload({
            "product_name": r["name"],
            "post_link": data.post_link,
            "category": data.category,
            "description": data.description,
            "price": r.get("price"),
            "discount_price": r.get("discount_price"),
            "stock": r.get("stock"),
        })
        if not is_valid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Product has validation errors: {'; '.join(e.get('error','') for e in errors)}",
            )

    from app.modules.billing.services import page_account_service
    acc = page_account_service.get_for_page(db, page.id)
    if acc is None or acc.product_slots_purchased <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="No active subscription. Ask admin to attach a plan before uploading products.",
        )
    new_group = not product_service.group_exists(db, page.id, key)
    if not data.variants and not new_group:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="A product with this name already exists. Add variants to it, or use another name.")
    if data.variants and not new_group and \
            product_service.variant_count(db, page.id, key) + len(rows_in) > variant_service.MAX_VARIANTS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"A product can have at most {variant_service.MAX_VARIANTS} variants.")
    occupied = _count_occupied_slots(db, page.id)
    if new_group and occupied >= acc.product_slots_purchased:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Product slot cap reached: {acc.product_slots_purchased} slot(s) on your plan, "
                f"{occupied} already in use. Delete a product or ask admin to upgrade the plan."
            ),
        )

    for r in rows_in:
        existing = product_service.find_product_by_name(db, page.id, r["name"])
        if existing is not None:
            raise _duplicate_name_error(existing)

    products = [
        models.Product(
            page_id=page.id,
            product_name=r["name"],
            base_name=base,
            group_key=key,
            variant_attrs=r["attrs"],
            category=data.category,
            description=data.description,
            price=r.get("price"),
            discount_price=r.get("discount_price"),
            stock=r.get("stock"),
            post_link=data.post_link,
            review_status=ReviewStatus.PENDING,
        )
        for r in rows_in
    ]
    db.add_all(products)
    try:
        code = variant_service.ensure_code(db, page.id, key)
        db.commit()
    except IntegrityError:
        # Lost a race with a concurrent request for the same name.
        db.rollback()
        existing = product_service.find_product_by_name(db, page.id, rows_in[0]["name"])
        if existing is None:
            raise
        raise _duplicate_name_error(existing)
    for p in products:
        db.refresh(p)
    out = _serialize(products[0], code)
    if data.variants:
        out["items"] = [_serialize(p, code) for p in products]
    return ok(out, "Product saved. Send for review when ready." if not data.variants
              else f"{len(products)} variants saved. Send for review when ready.")


@router.patch("/{product_id}")
def edit_product(product_id: uuid.UUID, data: ProductCreate,
                 page: models.Page = Depends(get_current_page),
                 db: Session = Depends(get_db)):
    """Edit a pending or rejected product."""
    product = (
        db.query(models.Product)
        .filter(models.Product.id == product_id, models.Product.page_id == page.id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    if product.review_status not in (ReviewStatus.PENDING, ReviewStatus.REJECTED, ReviewStatus.FAILED):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot edit a product with status '{product.review_status}'. Only pending or rejected products can be edited.",
        )

    is_valid, errors = validate_product_upload({
        "product_name": data.product_name,
        "post_link": data.post_link,
        "category": data.category,
        "description": data.description,
        "price": data.price,
        "discount_price": data.discount_price,
        "stock": data.stock,
    })
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Product has validation errors: {'; '.join(e.get('error','') for e in errors)}",
        )

    from app.modules.catalog.services import product_service, variant_service
    if product.variant_attrs or data.variant_attrs is not None:
        # A variant keeps its shared base name; its own name follows its values.
        base = product.base_name or product.product_name
        attrs = (variant_service.clean_attrs(db, data.variant_attrs) if data.variant_attrs is not None
                 else product.variant_attrs)
        if not attrs:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="A variant needs at least one attribute value.")
        name = variant_service.display_name(base, attrs)
        product.base_name = base
        product.group_key = product.group_key or variant_service.group_key(base)
        product.variant_attrs = attrs
    else:
        name = data.product_name.strip()
        product.base_name = name
        product.group_key = variant_service.group_key(name)
    existing = product_service.find_product_by_name(db, page.id, name, exclude_id=product.id)
    if existing is not None:
        raise _duplicate_name_error(existing)

    product.product_name = name
    product.category = data.category
    product.description = data.description
    product.price = data.price
    product.discount_price = data.discount_price
    product.stock = data.stock
    product.post_link = data.post_link
    if product.review_status in (ReviewStatus.REJECTED, ReviewStatus.FAILED):
        product.review_status = ReviewStatus.PENDING
        product.rejection_reason = None
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = product_service.find_product_by_name(db, page.id, name, exclude_id=product.id)
        if existing is None:
            raise
        raise _duplicate_name_error(existing)
    db.refresh(product)
    return ok(_serialize(product), "Product updated.")


@router.post("/{product_id}/submit-for-review")
def request_review(product_id: uuid.UUID,
                   page: models.Page = Depends(get_current_page),
                   db: Session = Depends(get_db)):
    """Send a product for admin review (pending → requested)."""
    product = (
        db.query(models.Product)
        .filter(models.Product.id == product_id, models.Product.page_id == page.id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    if product.review_status not in (ReviewStatus.PENDING,):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot request review from '{product.review_status}' status. Only pending products can be submitted.",
        )

    is_valid, errors = validate_product_upload({
        "product_name": product.product_name,
        "post_link": product.post_link,
        "category": product.category,
        "description": product.description,
        "price": float(product.price) if product.price else None,
        "stock": product.stock,
    })
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Product has validation errors: {'; '.join(e.get('error','') for e in errors)}",
        )

    from app.modules.billing.services import page_account_service
    acc = page_account_service.get_for_page(db, page.id)
    if acc is None or acc.product_slots_purchased <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="No active subscription. Ask admin to attach a plan first.",
        )
    occupied = _count_occupied_slots(db, page.id)
    if occupied > acc.product_slots_purchased:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Product slot cap reached: {acc.product_slots_purchased} slot(s) on your plan, "
                f"{occupied} already in use."
            ),
        )

    product.review_status = ReviewStatus.SUBMITTED
    db.commit()
    db.refresh(product)
    return ok(_serialize(product), "✅ Submitted for admin review.")


@router.post("/bulk-submit")
def bulk_request_review(payload: dict,
                        page: models.Page = Depends(get_current_page),
                        db: Session = Depends(get_db)):
    """Bulk send pending products for review.

    Request body: { "upload_ids": ["id1", "id2"] }
    """
    raw_ids = payload.get("upload_ids", [])
    if not raw_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No product IDs provided")

    try:
        product_ids = [uuid.UUID(str(i)) for i in raw_ids]
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid product ID format")

    from app.modules.billing.services import page_account_service
    acc = page_account_service.get_for_page(db, page.id)
    if acc is None or acc.product_slots_purchased <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="No active subscription. Ask admin to attach a plan first.",
        )

    submitted = []
    skipped = []
    for pid in product_ids:
        product = (
            db.query(models.Product)
            .filter(models.Product.id == pid, models.Product.page_id == page.id)
            .first()
        )
        if not product:
            skipped.append({"id": str(pid), "reason": "not_found"})
            continue
        if product.review_status != ReviewStatus.PENDING:
            skipped.append({"id": str(pid), "reason": f"status_{product.review_status}"})
            continue
        product.review_status = ReviewStatus.SUBMITTED
        submitted.append(str(pid))

    db.commit()

    message = f"✅ {len(submitted)} product(s) submitted for review."
    if skipped:
        message += f" Skipped {len(skipped)} (wrong status or not found)."

    return ok(
        {"submitted_count": len(submitted), "skipped_count": len(skipped), "skipped": skipped},
        message,
    )


@router.get("/csv-template", summary="Demo CSV for the chosen attribute names")
def csv_template(attributes: str = "",
                 page: models.Page = Depends(get_current_page),
                 db: Session = Depends(get_db)):
    """A CSV to fill in: product name, link, category, description, one column per chosen attribute, then
    price, discount price and stock. Rows with the same product name are variants of one product."""
    from app.modules.catalog.services import attribute_service
    active = {a.key: a for a in attribute_service.list_active(db)}
    keys = [k.strip().lower() for k in attributes.split(",") if k.strip()]
    unknown = [k for k in keys if k not in active]
    if unknown:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Unknown attribute(s): {', '.join(unknown)}.")
    keys = list(dict.fromkeys(keys))
    link = "https://www.facebook.com/yourpage/posts/123456789"
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["product_name", "post_link", "category", "description", *keys,
                     "price", "discount_price", "stock"])
    if keys:
        samples = [("Red", "M"), ("Red", "L"), ("Blue", "M")]
        for i, sample in enumerate(samples):
            values = [(sample[j % 2] if j < 2 else f"Value {j + 1}") for j in range(len(keys))]
            writer.writerow(["Cotton T-Shirt", link, "Clothing", "Soft cotton t-shirt", *values,
                             500 + i * 20, "", 10 + i * 5])
    writer.writerow(["Water Bottle 1L", link, "Home", "Steel water bottle", *[""] * len(keys), 350, 320, 25])
    return Response(content=out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="products-demo.csv"'})


@router.get("")
def list_products(offset: int = 0, limit: int = 20,
                  page: models.Page = Depends(get_current_page),
                  db: Session = Depends(get_db)):
    """List all products for this page (all statuses)."""
    products = (
        db.query(models.Product)
        .filter(models.Product.page_id == page.id)
        .order_by(models.Product.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    from app.modules.catalog.services import variant_service
    codes = variant_service.codes_for(db, page.id, [p.group_key for p in products])
    return ok([_serialize(p, codes.get(p.group_key)) for p in products], f"Found {len(products)} products.")


@router.get("/{product_id}")
def get_product(product_id: uuid.UUID,
                page: models.Page = Depends(get_current_page),
                db: Session = Depends(get_db)):
    """Get details of a product including review status and rejection reason."""
    product = (
        db.query(models.Product)
        .filter(models.Product.id == product_id, models.Product.page_id == page.id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    return ok(_serialize(product), "Product details retrieved.")


@router.delete("/{product_id}")
def delete_product(product_id: uuid.UUID,
                   page: models.Page = Depends(get_current_page),
                   db: Session = Depends(get_db)):
    """Delete a pending or rejected product. Live or requested products cannot be deleted here."""
    product = (
        db.query(models.Product)
        .filter(models.Product.id == product_id, models.Product.page_id == page.id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    if product.review_status not in (ReviewStatus.PENDING, ReviewStatus.SUBMITTED, ReviewStatus.REJECTED, ReviewStatus.FAILED):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot delete a product with status '{product.review_status}'. Products under processing or already live cannot be deleted here.",
        )

    db.delete(product)
    db.commit()
    return ok(None, "Product deleted.")


@router.post("/csv")
async def upload_products_csv(
    file: UploadFile = File(...),
    page: models.Page = Depends(get_current_page),
    db: Session = Depends(get_db),
):
    """Bulk upload products from CSV. Each row lands as pending.

    CSV columns: product_name, post_link, category, description, price, discount_price, stock.
    Attribute columns (see GET /csv-template) turn rows with the same product name into variants of
    one product. Plan slot cap is enforced per product, not per variant.
    """
    if not file.filename.endswith(".csv"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="File must be CSV format")

    from app.modules.billing.services import page_account_service
    acc = page_account_service.get_for_page(db, page.id)
    if acc is None or acc.product_slots_purchased <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="No active subscription. Ask admin to attach a plan before uploading products.",
        )
    occupied = _count_occupied_slots(db, page.id)
    available = acc.product_slots_purchased - occupied
    if available <= 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Product slot cap reached: {acc.product_slots_purchased} slot(s) on your plan, "
                f"{occupied} already in use."
            ),
        )

    try:
        content = await file.read()
        # utf-8-sig: Excel writes a byte-order mark that would otherwise glue
        # itself to the first header ("\ufeffproduct_name") and fail every row.
        csv_reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
        if not csv_reader.fieldnames:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="CSV file is empty")
        csv_reader.fieldnames = [(name or "").strip().lower() for name in csv_reader.fieldnames]

        missing = [c for c in _CSV_REQUIRED_COLUMNS if c not in csv_reader.fieldnames]
        if missing:
            logger.warning(
                "[CSV IMPORT] page=%s rejected the whole file: missing required column(s) %s (found: %s)",
                page.id, ", ".join(missing), ", ".join(csv_reader.fieldnames),
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"CSV is missing required column(s): {', '.join(missing)}. "
                    f"Columns found: {', '.join(n for n in csv_reader.fieldnames if n) or 'none'}. "
                    f"Required: {', '.join(_CSV_REQUIRED_COLUMNS)}."
                ),
            )

        from app.modules.catalog.services import product_service, variant_service
        attr_columns = variant_service.attribute_columns(db, csv_reader.fieldnames)

        total_rows = 0
        rows: list[dict] = []
        parse_errors: list[dict] = []
        rejected: list[dict] = []
        for row_num, row in enumerate(csv_reader, start=2):
            total_rows += 1
            try:
                payload = {
                    "product_name": (row.get("product_name") or "").strip(),
                    "post_link": (row.get("post_link") or "").strip(),
                    "category": (row.get("category") or "").strip() or None,
                    "description": (row.get("description") or "").strip() or None,
                    "price": float(row.get("price", 0)) if (row.get("price") or "").strip() else None,
                    "discount_price": float(row.get("discount_price", 0)) if (row.get("discount_price") or "").strip() else None,
                    "stock": int(row.get("stock", 0)) if (row.get("stock") or "").strip() else None,
                }
            except ValueError as e:
                parse_errors.append({"row": row_num, "message": f"Invalid data format: {e}"})
                continue
            # Same rules the worker applies — checked here so the owner hears
            # about bad rows now, with reasons, instead of "N failed" later.
            is_valid, errors = validate_product_upload(payload)
            if not is_valid:
                rejected.append({
                    "row": row_num,
                    "product_name": payload["product_name"] or None,
                    "reasons": [_clean_reason(e.get("error", "")) for e in errors],
                })
                continue
            rows.append({**payload, "_row_num": row_num,
                         "attrs": {k: (row.get(k) or "").strip() for k in attr_columns}})

        # Rows with the same product name become variants of one product. Names are unique per page
        # (uq_products_page_product_name): a re-uploaded file, or a repeated name inside this file,
        # is reported here with a clear reason instead of as a row-level database error in the job.
        rows, plan_rejected, new_groups = variant_service.plan_csv_rows(db, page.id, rows)
        rejected = sorted(rejected + plan_rejected, key=lambda item: item["row"])

        bad_reasons = [r for item in rejected for r in item["reasons"]] + [e["message"] for e in parse_errors]
        if bad_reasons:
            logger.warning(
                "[CSV IMPORT] page=%s %d of %d row(s) rejected before queueing — top reasons: %s",
                page.id, len(rejected) + len(parse_errors), total_rows, _top_reasons(bad_reasons),
            )

        if total_rows == 0:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The CSV has a header but no data rows.")

        if not rows:
            first = [f"Row {item['row']}: {'; '.join(item['reasons'])}" for item in rejected[:3]]
            first += [f"Row {e['row']}: {e['message']}" for e in parse_errors[:max(0, 3 - len(first))]]
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"No row could be imported — {len(rejected) + len(parse_errors)} of {total_rows} rejected. "
                    + " | ".join(first)
                ),
            )

        # Reject the whole file if it would exceed the slot cap.
        # Partial imports are confusing — the owner should know upfront that
        # their plan is too small rather than discovering only some rows landed.
        if new_groups > available:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"CSV has {new_groups} new product(s) but only {available} slot(s) remaining "
                    f"({acc.product_slots_purchased} purchased, {occupied} in use). "
                    f"Remove some existing products first, or ask admin to upgrade your plan."
                ),
            )

        slot_ids = [f"csv-row-{r['_row_num']}" for r in rows]
        job = job_tracker_service.create_job(db, "csv_import", page.id, slot_ids)

        from app.integrations.arq_queue import get_arq_pool
        pool = await get_arq_pool()
        await pool.enqueue_job("import_csv_rows_task", str(job.id), str(page.id), rows)

        logger.info(
            f"[CSV IMPORT] Page {page.id} enqueued job {job.id} — "
            f"{len(rows)} rows, {len(parse_errors)} parse errors"
        )

        return ok(
            {
                "job_id": str(job.id),
                "total_rows": len(rows),
                "parse_errors": parse_errors,
                "rejected_count": len(rejected),
                "rejected_rows": rejected[:_MAX_REJECTED_RETURNED],
            },
            f"📥 CSV queued — {len(rows)} row(s) importing in the background."
            + (f" {len(rejected)} row(s) were rejected." if rejected else ""),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"CSV upload failed: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Failed to process CSV: {e}")
