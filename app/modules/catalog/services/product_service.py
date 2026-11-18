"""Product service — cross-module read helpers so other modules never
import from modules.catalog.repositories directly (module-boundary rule 2)."""
import uuid
from decimal import Decimal
from sqlalchemy.orm import Session
from app import models
from app.modules.catalog.repositories import product_repo, product_lookup_repo


def sellable_by_ids(db: Session, page_id: uuid.UUID, ids: list[str]) -> list[models.Product]:
    """Sellable (live, not on hold) products of a page by id, in the order given."""
    return product_lookup_repo.get_sellable_by_ids(db, page_id, ids)


def discount_summary(db: Session, page_id: uuid.UUID) -> tuple[int, int]:
    return product_repo.discount_summary(db, page_id)


def count_products_for_page(db: Session, page_id: uuid.UUID) -> int:
    return product_repo.count_for_page(db, page_id)


def find_by_post_link_for_page(db: Session, page_id, url: str):
    return product_lookup_repo.find_by_post_link_for_page(db, page_id, url)


def get_by_name_for_page(db: Session, page_id, name: str, **kwargs):
    return product_lookup_repo.get_by_name_for_page(db, page_id, name, **kwargs)


def get_by_id_for_page(db: Session, product_id, page_id):
    return product_repo.get_by_id_for_page(db, product_id, page_id)


def top_selling_for_page(db: Session, page_id, limit: int = 100):
    return product_repo.top_selling_for_page(db, page_id, limit=limit)


def pending_quantity_map(db: Session, page_id) -> dict:
    return product_repo.pending_quantity_map(db, page_id)


def next_preorder_line(db: Session, product_id):
    return product_repo.next_preorder_line(db, product_id)


def increment_sold_count(db: Session, product_id, quantity) -> None:
    product_repo.increment_sold_count(db, product_id, quantity)


def status_breakdown(db: Session, page_id) -> dict:
    return product_repo.product_status_breakdown(db, page_id)


def get_by_id(db: Session, product_id) -> models.Product | None:
    return product_repo.get_by_id(db, product_id)


def get_product_name(db: Session, product_id) -> str | None:
    return product_repo.get_name(db, product_id)


def stock_by_ids(db: Session, product_ids) -> dict:
    return product_repo.stock_by_ids(db, product_ids)


def count_slot_occupying_products(db: Session, page_id: uuid.UUID) -> int:
    return product_repo.count_slot_occupying_for_page(db, page_id)


def count_listed_products(db: Session, page_id: uuid.UUID) -> int:
    return product_repo.count_listed_for_page(db, page_id)


def group_keys_for_ids(db: Session, page_id: uuid.UUID, ids: list[str]) -> dict[str, str]:
    return product_repo.group_keys_for_ids(db, page_id, ids)


def slot_holding_keys(db: Session, page_id: uuid.UUID, keys: set[str]) -> set[str]:
    return product_repo.slot_holding_keys(db, page_id, keys)


def group_exists(db: Session, page_id: uuid.UUID, group_key: str) -> bool:
    return product_repo.group_exists(db, page_id, group_key)


def variant_count(db: Session, page_id: uuid.UUID, group_key: str) -> int:
    return product_repo.variant_count(db, page_id, group_key)


def existing_product_names(db: Session, page_id: uuid.UUID, names: list[str]) -> set[str]:
    return product_lookup_repo.existing_names_for_page(db, page_id, names)


def name_key(name: str) -> str:
    return product_lookup_repo.name_key(name)


def find_product_by_name(db: Session, page_id: uuid.UUID, name: str,
                         exclude_id: uuid.UUID | None = None) -> models.Product | None:
    return product_lookup_repo.get_any_by_name_for_page(db, page_id, name, exclude_id)


def sellable_starting_with(db: Session, page_id: uuid.UUID, word: str, limit: int = 8) -> list[models.Product]:
    """Sellable products whose name starts with `word` (a brand)."""
    return product_lookup_repo.sellable_starting_with(db, page_id, word, limit)


def product_names_containing_any(db: Session, page_id: uuid.UUID, words: list[str]) -> list[str]:
    return product_lookup_repo.names_containing_any(db, page_id, words)


def count_product_groups(db: Session, page_id: uuid.UUID, live_only: bool = False) -> int:
    """Products, not variant rows: a product with all its variants counts once."""
    return product_repo.count_products_grouped(db, page_id, live_only)


def cost_totals_for_page(db: Session, page_id: uuid.UUID) -> tuple[float, float]:
    return product_repo.cost_totals_for_page(db, page_id)


def list_page_products(
    db: Session,
    page_id: uuid.UUID,
    offset: int = 0,
    limit: int = 20,
    only_ok: bool = False,
) -> list[models.Product]:
    """List products for a page (newest first). If only_ok, restrict to
    normalization_status == 'ok' (the page-owner view)."""
    return product_repo.list_for_page(db, page_id, offset=offset, limit=limit, only_ok=only_ok)


def list_all_page_products(db: Session, page_id: uuid.UUID) -> list[models.Product]:
    """Return every product for a page (used by admin cost summary)."""
    return product_repo.list_all_for_page(db, page_id)


def get_page_product(
    db: Session, product_id: uuid.UUID, page_id: uuid.UUID
) -> models.Product | None:
    return product_repo.get_by_id_for_page(db, product_id, page_id)


def find_duplicate_for_page(
    db: Session, page_id: uuid.UUID, product_name: str, exclude_product_id: uuid.UUID | None = None
) -> dict | None:
    """Return a product with the same name on this page, if one exists.
    Returns None if no duplicate."""
    needle = (product_name or "").strip()
    if not needle:
        return None
    existing = product_lookup_repo.find_by_lower_name(db, page_id, needle, exclude_product_id)
    if existing is not None:
        return {"match_type": "product", "record": existing}
    return None


# Fields overlaid by S7.M2 merge — pure page-owner-editable data. Enrichment
# outputs (enriched_metadata, embeddings, normalization_*) are intentionally
# NOT touched so the row keeps its existing bot behaviour. Embeddings can
# go stale when description / category / name change; re-enrichment is a
# deliberate follow-up (see ledger).
MERGEABLE_PRODUCT_FIELDS = (
    "category", "description", "price", "discount_price", "stock", "post_link"
)


def merge_upload_data_into_product(
    db: Session, product: models.Product, data: dict
) -> models.Product:
    """S7.M2 — overlay non-null upload fields onto an existing live Product
    row in-place. product_name is preserved (used as the merge key); other
    fields are updated only when the incoming value is non-null so a merge
    never clears an existing value with an empty form field."""
    for field in MERGEABLE_PRODUCT_FIELDS:
        value = data.get(field)
        if value is None:
            continue
        if field in ("price", "discount_price") and not isinstance(value, Decimal):
            value = Decimal(str(value))
        setattr(product, field, value)
    product.version = (product.version or 0) + 1
    db.commit()
    db.refresh(product)
    return product


def list_distinct_categories_for_page(
    db: Session, page_id: uuid.UUID
) -> list[str | None]:
    """Distinct category values present on the page's products."""
    return product_repo.list_distinct_categories_for_page(db, page_id)


def first_product_created_at_by_page(db, page_ids):
    """S3.M6 pass-through so admin metrics service can compute TTFV
    without touching catalog.repositories directly (rule 2)."""
    return product_repo.first_created_at_by_page(db, page_ids)


def list_products_by_category(
    db: Session,
    page_id: uuid.UUID,
    category: str,
    limit: int = 6,
) -> list[models.Product]:
    """Highest-stock-first products in a specific category on a page."""
    return product_repo.list_by_category_for_page(db, page_id, category, limit=limit)


# ── Bulk admin actions (S3.M2) ────────────────────────────────────────────

def bulk_action(db: Session, action: str, product_ids: list[uuid.UUID]) -> dict:
    """Admin-only bulk operation. Supported actions:
    - delete         → remove the row
    - deactivate     → set stock = 0 (product exists, out-of-stock filters hide)
    - activate       → set stock = 1 (placeholder minimum; page owner edits)

    Plan's "activate/deactivate" mapped through stock because there is no
    dedicated is_active column. Returns per-id success/failure so the UI
    can render partial results.
    """
    from fastapi import HTTPException, status
    action = (action or "").lower().strip()
    if action not in ("delete", "activate", "deactivate"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Unknown bulk action: '{action}'")

    succeeded: list[str] = []
    failed: list[dict] = []
    for pid in product_ids:
        try:
            if action == "delete":
                name = product_repo.delete_by_id(db, pid)
                if not name:
                    failed.append({"product_id": str(pid), "error": "not_found"})
                    continue
            else:
                product = product_repo.get_by_id(db, pid)
                if not product:
                    failed.append({"product_id": str(pid), "error": "not_found"})
                    continue
                product_repo.set_stock(db, product, 0 if action == "deactivate" else 1)
            succeeded.append(str(pid))
        except Exception as exc:
            failed.append({"product_id": str(pid), "error": str(exc)})

    return {
        "action": action,
        "succeeded_count": len(succeeded),
        "failed_count": len(failed),
        "succeeded": succeeded,
        "failed": failed,
    }


def example_names(db: Session, page_id: uuid.UUID, n: int = 10) -> list[str]:
    """Up to n product names: the shop's main category first (half of them), then the others in turn."""
    from app.modules.catalog.repositories import product_lookup_repo
    by_cat: dict[str, list[str]] = {}
    for cat, name in product_lookup_repo.sellable_names_by_category(db, page_id):
        by_cat.setdefault(cat, []).append(name)
    lists = [sorted(v) for _, v in sorted(by_cat.items(), key=lambda kv: -len(kv[1]))]
    out: list[str] = []
    if lists:
        main = lists[0]
        step = max(1, len(main) // max(1, n // 2))          # spread over the main category, not just "A…"
        out = main[::step][: n // 2 if len(lists) > 1 else n]
        lists[0] = [x for x in main if x not in out]
    while len(out) < n and any(lists):
        for lst in lists:
            if lst and len(out) < n:
                out.append(lst.pop(0))
    return out
