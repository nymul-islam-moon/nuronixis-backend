"""Edit or delete a whole product (all its variant rows) from the Page owner's panel.

The owner edits a product, not a row: its name, the fields every variant shares (post link, category,
description) and its variants (attribute values with their own price, discount and stock).

- Only rows not yet sent or sent back (pending, rejected, failed) change. Rows in review or live stay as they are.
- Renaming a product to the name of another product merges it into that product: a misspelled "Polo Tshrt (red)"
  renamed "Polo Tshirt" becomes a variant of Polo Tshirt and stops counting as a product of its own.
- A variant value may appear only once per product.
"""
from __future__ import annotations

import uuid

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.constants import ReviewStatus
from app.modules.catalog.repositories import product_repo
from app.modules.catalog.services import product_service, variant_service
from app.modules.catalog.services.product_upload_validation import validate_product_upload

EDITABLE = (ReviewStatus.PENDING, ReviewStatus.REJECTED, ReviewStatus.FAILED)
LOCKED = (ReviewStatus.SUBMITTED, ReviewStatus.PROCESSING, ReviewStatus.LIVE)
DELETABLE = (ReviewStatus.PENDING, ReviewStatus.SUBMITTED, ReviewStatus.REJECTED, ReviewStatus.FAILED)
ALL = EDITABLE + LOCKED


def _err(code: int, detail: str) -> HTTPException:
    return HTTPException(status_code=code, detail=detail)


def _anchor(db: Session, page_id: uuid.UUID, product_id: uuid.UUID) -> models.Product:
    row = product_repo.get_by_id_for_page(db, product_id, page_id)
    if row is None:
        raise _err(status.HTTP_404_NOT_FOUND, "Product not found")
    return row


def rows_of(db: Session, page_id: uuid.UUID, anchor: models.Product) -> list[models.Product]:
    """Every row of the anchor's product, in any review state."""
    if anchor.group_key:
        return product_repo.group_rows(db, page_id, anchor.group_key, ALL) or [anchor]
    return [anchor]


def _check_fields(name: str, shared: dict, price, discount_price, stock) -> None:
    is_valid, errors = validate_product_upload({
        "product_name": name, "post_link": shared["post_link"], "category": shared["category"],
        "description": shared["description"], "price": price, "discount_price": discount_price, "stock": stock,
    })
    if not is_valid:
        raise _err(status.HTTP_400_BAD_REQUEST,
                   f"{name}: {'; '.join(e.get('error', '') for e in errors)}")


def save(db: Session, page_id: uuid.UUID, product_id: uuid.UUID, data: dict) -> list[models.Product]:
    """data: product_name, post_link, category, description, price, discount_price, stock (plain product),
    variants: [{id?, attrs, price, discount_price, stock}]. Returns the product's rows after saving."""
    anchor = _anchor(db, page_id, product_id)
    rows = rows_of(db, page_id, anchor)
    editable = {r.id: r for r in rows if r.review_status in EDITABLE}
    locked = [r for r in rows if r.review_status in LOCKED]
    if not editable:
        raise _err(status.HTTP_400_BAD_REQUEST,
                   "Nothing to edit: every variant of this product is in review or live.")

    base = (data.get("product_name") or "").strip()
    if not base:
        raise _err(status.HTTP_400_BAD_REQUEST, "Product name is required.")
    shared = {"post_link": (data.get("post_link") or "").strip(), "category": data.get("category"),
              "description": data.get("description")}
    variants = data.get("variants") or []
    key = variant_service.group_key(base)
    old_key = anchor.group_key or variant_service.group_key(anchor.base_name or anchor.product_name)

    # ── Where the product ends up: the same product, a renamed one, or merged into another ──
    target_rows: list[models.Product] = []
    if key != old_key:
        if locked:
            raise _err(status.HTTP_409_CONFLICT,
                       "Some variants of this product are in review or live, so its name cannot change. "
                       "Delete the misspelled variants instead and add them to the right product.")
        target_rows = product_repo.group_rows(db, page_id, key, ALL)
        plain = product_service.find_product_by_name(db, page_id, base)
        if plain is not None and not plain.group_key and plain.id not in editable:
            target_rows = target_rows or [plain]
        if target_rows:
            if any(not r.variant_attrs for r in target_rows):
                raise _err(status.HTTP_409_CONFLICT,
                           f'"{target_rows[0].base_name or target_rows[0].product_name}" is a product without '
                           f"variants, so this product cannot join it. Use another name.")
            if not variants:
                raise _err(status.HTTP_409_CONFLICT,
                           f'"{target_rows[0].base_name}" has variants: give this product a value '
                           f"(like a size or colour) to add it to that product.")
            base = target_rows[0].base_name or base          # the existing product's spelling wins

    if not variants:
        if len(rows) != 1:
            raise _err(status.HTTP_400_BAD_REQUEST,
                       "This product has variants: keep at least one value, or delete the product.")
        row = anchor
        _check_fields(base, shared, data.get("price"), data.get("discount_price"), data.get("stock"))
        existing = product_service.find_product_by_name(db, page_id, base, exclude_id=row.id)
        if existing is not None:
            raise _err(status.HTTP_409_CONFLICT, f'You already have a product named "{existing.product_name}".')
        _apply(row, base, key, {}, shared,
               data.get("price"), data.get("discount_price"), data.get("stock"))
        db.commit()
        return [row]

    # ── Plan the variant rows ──
    planned: list[dict] = []
    for v in variants:
        rid = v.get("id")
        if rid is not None:
            rid = uuid.UUID(str(rid))
            if rid not in editable:
                raise _err(status.HTTP_400_BAD_REQUEST,
                           "A variant in review or live cannot be changed here.")
        attrs = variant_service.clean_attrs(db, v.get("attrs"))
        if not attrs:
            raise _err(status.HTTP_400_BAD_REQUEST,
                       "Every variant needs a value, like a size or a colour.")
        planned.append({"id": rid, "attrs": attrs, "price": v.get("price"),
                        "discount_price": v.get("discount_price"), "stock": v.get("stock")})

    fixed = locked + [r for r in target_rows if r.id not in editable]
    if len(fixed) + len(planned) > variant_service.MAX_VARIANTS:
        raise _err(status.HTTP_400_BAD_REQUEST,
                   f"A product can have at most {variant_service.MAX_VARIANTS} variants.")
    seen: dict[str, str] = {}
    for attrs in [r.variant_attrs or {} for r in fixed] + [p["attrs"] for p in planned]:
        label = variant_service.label(attrs)
        k = product_service.name_key(label)
        if k in seen:
            raise _err(status.HTTP_400_BAD_REQUEST, f'"{base}" already has the variant "{label}".')
        seen[k] = label

    # A new value that matches a removed row reuses that row (no delete-then-insert of the same name).
    kept = {p["id"] for p in planned if p["id"]}
    spare = {product_service.name_key(variant_service.label(r.variant_attrs or {})): r
             for rid, r in editable.items() if rid not in kept}
    for p in planned:
        if p["id"] is None:
            reuse = spare.pop(product_service.name_key(variant_service.label(p["attrs"])), None)
            if reuse is not None:
                p["id"] = reuse.id
                kept.add(reuse.id)

    in_product = set(editable) | {r.id for r in fixed}
    for p in planned:
        name = variant_service.display_name(base, p["attrs"])
        _check_fields(name, shared, p["price"], p["discount_price"], p["stock"])
        existing = product_service.find_product_by_name(db, page_id, name, exclude_id=p["id"])
        if existing is not None and existing.id not in in_product:
            raise _err(status.HTTP_409_CONFLICT, f'You already have a product named "{existing.product_name}".')

    # ── Apply ──
    for rid, row in editable.items():
        if rid not in kept:
            db.delete(row)
    db.flush()
    for p in planned:
        row = editable.get(p["id"]) if p["id"] else None
        if row is None:
            row = models.Product(page_id=page_id, review_status=ReviewStatus.PENDING)
            db.add(row)
        _apply(row, base, key, p["attrs"], shared, p["price"], p["discount_price"], p["stock"])
    variant_service.ensure_code(db, page_id, key)
    db.commit()
    return product_repo.group_rows(db, page_id, key, ALL)


def _apply(row: models.Product, base: str, key: str, attrs: dict, shared: dict, price, discount_price, stock) -> None:
    row.product_name = variant_service.display_name(base, attrs)
    row.base_name = base
    row.group_key = key
    row.variant_attrs = attrs
    row.post_link = shared["post_link"]
    row.category = shared["category"]
    row.description = shared["description"]
    row.price, row.discount_price, row.stock = price, discount_price, stock
    if row.review_status in (ReviewStatus.REJECTED, ReviewStatus.FAILED):
        row.review_status = ReviewStatus.PENDING
        row.rejection_reason = None


def delete(db: Session, page_id: uuid.UUID, product_id: uuid.UUID) -> int:
    """Delete every row of the product that is not live or being processed. Returns how many."""
    anchor = _anchor(db, page_id, product_id)
    gone = [r for r in rows_of(db, page_id, anchor) if r.review_status in DELETABLE]
    if not gone:
        raise _err(status.HTTP_400_BAD_REQUEST,
                   "Nothing to delete: the variants of this product are live or being processed.")
    for r in gone:
        db.delete(r)
    db.commit()
    return len(gone)
