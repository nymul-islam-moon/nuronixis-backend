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
from fastapi import APIRouter, Depends, HTTPException, Query, status, UploadFile, File, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.auth import get_current_page
from app import models
from app.modules.catalog.repositories import product_repo
from app.modules.catalog.services import csv_import_service, job_tracker_service, review_notices, slot_service
from app.modules.catalog.services.csv_import_service import MAX_REJECTED_RETURNED
from app.modules.catalog.services.product_upload_validation import validate_product_upload
from app.core.api_response import ok, paginated
from app.core.list_query import ListParams, list_params
from pydantic import BaseModel
from typing import Optional
from app.constants import ReviewStatus

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/page/uploads", tags=["page-uploads"])

def _duplicate_name_error(existing: models.Product) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f'You already have a product named "{existing.product_name}" (status: {existing.review_status}). '
            f"Edit that product, or use a different name."
        ),
    )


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

    Plan slots are checked when products are sent for review (slot_service); an upload may go over the plan,
    up to the slots + slot_service.PENDING_HEADROOM products waiting, so misspelled names can be fixed.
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

    slot_service.purchased_slots(db, page.id)
    new_group = not product_service.group_exists(db, page.id, key)
    if not data.variants and not new_group:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="A product with this name already exists. Add variants to it, or use another name.")
    if data.variants and not new_group and \
            product_service.variant_count(db, page.id, key) + len(rows_in) > variant_service.MAX_VARIANTS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"A product can have at most {variant_service.MAX_VARIANTS} variants.")
    slot_service.check_room_to_add(db, page.id, 1 if new_group else 0)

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
    product = product_repo.get_by_id_for_page(db, product_id, page.id)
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


class GroupVariantIn(BaseModel):
    id: Optional[uuid.UUID] = None          # an existing variant row; omitted for a new value
    attrs: dict[str, str]
    price: Optional[float] = None
    discount_price: Optional[float] = None
    stock: Optional[int] = None


class ProductGroupEdit(BaseModel):
    """A whole product: its name, the fields every variant shares, and its variants. Without variants the
    price / discount / stock here belong to the plain product."""
    product_name: str
    post_link: str
    category: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = None
    discount_price: Optional[float] = None
    stock: Optional[int] = None
    variants: list[GroupVariantIn] = []


@router.put("/{product_id}/group")
def save_product_group(product_id: uuid.UUID, data: ProductGroupEdit,
                       page: models.Page = Depends(get_current_page),
                       db: Session = Depends(get_db)):
    """Save a whole product from the edit panel. product_id is any variant row of it. Renaming it to another
    product's name adds its variants to that product (fixes a misspelled name in an uploaded file)."""
    from app.modules.catalog.services import product_group_service, variant_service
    try:
        rows = product_group_service.save(db, page.id, product_id, data.model_dump())
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="Two variants cannot swap their values in one save. Save one change at a time.")
    codes = variant_service.codes_for(db, page.id, [r.group_key for r in rows])
    return ok([_serialize(r, codes.get(r.group_key)) for r in rows], "Product saved.")


@router.delete("/{product_id}/group")
def delete_product_group(product_id: uuid.UUID,
                         page: models.Page = Depends(get_current_page),
                         db: Session = Depends(get_db)):
    """Delete a whole product (every variant not live or being processed)."""
    from app.modules.catalog.services import product_group_service
    n = product_group_service.delete(db, page.id, product_id)
    return ok({"deleted": n}, f"Deleted {n} variant(s).")


@router.post("/{product_id}/submit-for-review")
def request_review(product_id: uuid.UUID,
                   page: models.Page = Depends(get_current_page),
                   db: Session = Depends(get_db)):
    """Send a product for admin review (pending → requested)."""
    product = product_repo.get_by_id_for_page(db, product_id, page.id)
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

    slot_service.check_can_submit(db, page.id, [product])

    product.review_status = ReviewStatus.SUBMITTED
    db.commit()
    db.refresh(product)
    review_notices.refresh(db, page.id, submitted_now=True)
    return ok(_serialize(product), "✅ Submitted for admin review.")


@router.post("/bulk-submit")
def bulk_request_review(payload: dict,
                        page: models.Page = Depends(get_current_page),
                        db: Session = Depends(get_db)):
    """Bulk send pending products for review.

    Request body: { "upload_ids": ["id1", "id2"] }
    All or nothing on slots: refused (409) when the products, grouped, need more slots than are free.
    """
    raw_ids = payload.get("upload_ids", [])
    if payload.get("all_pending"):      # "send all": the server picks the rows, the browser never lists them
        from app.modules.catalog.repositories import product_list_repo  # noqa: PLC0415
        raw_ids = product_list_repo.pending_ids(db, page.id)
    if not raw_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No product IDs provided")

    try:
        product_ids = [uuid.UUID(str(i)) for i in raw_ids]
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid product ID format")

    slot_service.purchased_slots(db, page.id)

    to_send: list[models.Product] = []
    skipped = []
    for pid in product_ids:
        product = product_repo.get_by_id_for_page(db, pid, page.id)
        if not product:
            skipped.append({"id": str(pid), "reason": "not_found"})
            continue
        if product.review_status != ReviewStatus.PENDING:
            skipped.append({"id": str(pid), "reason": f"status_{product.review_status}"})
            continue
        to_send.append(product)

    slot_service.check_can_submit(db, page.id, to_send)
    submitted = []
    for product in to_send:
        product.review_status = ReviewStatus.SUBMITTED
        submitted.append(str(product.id))

    db.commit()
    if submitted:
        review_notices.refresh(db, page.id, submitted_now=True)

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
    """An empty CSV to fill in: only the column names — product name, link, category, description, one column per
    chosen attribute, then price, discount price and stock. Rows with the same product name are variants of one
    product."""
    from app.modules.catalog.services import attribute_service
    active = {a.key: a for a in attribute_service.list_active(db)}
    keys = [k.strip().lower() for k in attributes.split(",") if k.strip()]
    unknown = [k for k in keys if k not in active]
    if unknown:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Unknown attribute(s): {', '.join(unknown)}.")
    keys = list(dict.fromkeys(keys))
    out = io.StringIO()
    csv.writer(out).writerow(["product_name", "post_link", "category", "description", *keys,
                              "price", "discount_price", "stock"])          # the column names only, no sample rows
    return Response(content=out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="products-template.csv"'})


@router.get("")
def list_products(offset: int = 0, limit: int = 20,
                  page: models.Page = Depends(get_current_page),
                  db: Session = Depends(get_db)):
    """List all products for this page (all statuses)."""
    products = product_repo.list_for_page(db, page.id, offset, limit)
    from app.modules.catalog.services import variant_service
    codes = variant_service.codes_for(db, page.id, [p.group_key for p in products])
    return ok([_serialize(p, codes.get(p.group_key)) for p in products], f"Found {len(products)} products.")


@router.get("/queue")
def list_queue(params: ListParams = Depends(list_params),
               status_filter: Optional[str] = Query(None, alias="status"),
               page: models.Page = Depends(get_current_page),
               db: Session = Depends(get_db)):
    """The upload queue, one PRODUCT per item (a product with its variants): ?offset&limit&q&status. Products with a
    row that is not live yet, those needing the owner first. Each item is {key, name, code, rows: [every option]}.
    `counts` = products per status, `slots` = {occupied, listed, waiting} for the plan bar, `like_names` = likely
    misspellings among the shown products."""
    from app.modules.catalog.repositories import product_list_repo as repo
    from app.modules.catalog.services import variant_service
    keys, total = repo.queue_group_page(db, page.id, params, status_filter)
    rows = repo.rows_for_groups(db, page.id, keys)
    codes = variant_service.codes_for(db, page.id, [p.group_key for p in rows])
    by_key: dict[str, list[dict]] = {}
    for p in rows:
        by_key.setdefault(p.group_key or str(p.id), []).append(_serialize(p, codes.get(p.group_key)))
    items = []
    for key in keys:
        group_rows = by_key.get(key, [])
        head = group_rows[0] if group_rows else {}
        items.append({"key": key, "name": head.get("base_name") or head.get("product_name"),
                      "code": next((r["code"] for r in group_rows if r["code"] is not None), None), "rows": group_rows})
    response = paginated(items, total, params.offset, params.limit, "Upload queue retrieved.")
    response.data["counts"] = repo.queue_counts(db, page.id)
    response.data["slots"] = repo.queue_slots(db, page.id)
    response.data["like_names"] = repo.look_alikes(db, page.id, keys)
    return response


@router.get("/{product_id}")
def get_product(product_id: uuid.UUID,
                page: models.Page = Depends(get_current_page),
                db: Session = Depends(get_db)):
    """Get details of a product including review status and rejection reason."""
    product = product_repo.get_by_id_for_page(db, product_id, page.id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    return ok(_serialize(product), "Product details retrieved.")


@router.delete("/{product_id}")
def delete_product(product_id: uuid.UUID,
                   page: models.Page = Depends(get_current_page),
                   db: Session = Depends(get_db)):
    """Delete a pending or rejected product. Live or requested products cannot be deleted here."""
    product = product_repo.get_by_id_for_page(db, product_id, page.id)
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
    one product. Uploads may go over the plan (see slot_service); slots are checked when sending for review.
    """
    if not file.filename.endswith(".csv"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="File must be CSV format")

    slot_service.purchased_slots(db, page.id)

    try:
        content = await file.read()
        plan = csv_import_service.plan_import(db, page.id, content)
        rows, rejected, parse_errors = plan.rows, plan.rejected, plan.parse_errors
        # The whole file or nothing: refused only past the slots + headroom, the plan itself is
        # checked when the products are sent for review.
        slot_service.check_room_to_add(db, page.id, plan.new_groups)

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
                "rejected_rows": rejected[:MAX_REJECTED_RETURNED],
            },
            f"📥 CSV queued — {len(rows)} row(s) importing in the background."
            + (f" {len(rejected)} row(s) were rejected." if rejected else ""),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"CSV upload failed: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Failed to process CSV: {e}")
