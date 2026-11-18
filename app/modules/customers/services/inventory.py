"""Order-stock bookkeeping: reserve or split an order line against stock, promote waiting
pre-orders when stock arrives, release reserved stock, and manual stock adjustment."""

from typing import List, Tuple
from decimal import Decimal

from sqlalchemy.orm import Session

from app import models
from app.modules.customers.repositories import inventory_repo
import logging

logger = logging.getLogger(__name__)


class ShortStockError(Exception):
    """Raised by reserve_or_split when a requested qty exceeds available stock
    and backorder is disabled. Carries the details needed to explain the
    shortage to the customer."""

    def __init__(self, product_id, product_name: str, available: int, requested: int):
        self.product_id = product_id
        self.product_name = product_name
        self.available = int(available)
        self.requested = int(requested)
        super().__init__(
            f"Insufficient stock for {product_name}: "
            f"available {self.available}, requested {self.requested}"
        )


def reserve_or_split(
    db: Session,
    product_id,
    requested_qty: int,
    *,
    backorder_enabled: bool,
) -> Tuple[int, int]:
    """Reserve stock for one line item — all-or-nothing.

    Locks the product row with SELECT ... FOR UPDATE. Three outcomes:
      - qty <= available: decrement stock, return (qty, 0).
      - qty > available + backorder ON: no decrement, return (0, qty) —
        the entire line becomes preorder.
      - qty > available + backorder OFF: raise ShortStockError.

    Does NOT commit; the caller owns transaction scope so the reservation
    and Order/OrderItem inserts land atomically.
    """
    qty = int(requested_qty)
    if qty <= 0:
        return 0, 0

    locked = inventory_repo.get_product_for_update(db, product_id)
    if not locked:
        raise ShortStockError(product_id, "Unknown product", 0, qty)

    available = max(0, int(locked.stock or 0))
    if qty <= available:
        locked.stock = available - qty
        db.add(locked)
        return qty, 0

    if not backorder_enabled:
        raise ShortStockError(product_id, locked.product_name, available, qty)

    # Backorder on + short: whole line is preorder, stock untouched.
    return 0, qty


def get_product(db: Session, product_id):
    """A product row (stock and price), or None."""
    return inventory_repo.get_product(db, product_id)


def _section_items_subtotal(db: Session, section_id) -> Decimal:
    rows = inventory_repo.section_item_rows(db, section_id)
    total = Decimal("0")
    for price, qty in rows:
        total += Decimal(str(price or 0)) * int(qty or 0)
    return total


def _recompute_group_totals(db: Session, group: "models.OrderGroup") -> None:
    """Recompute section + group totals after items move between sections.
    Delivery lives on Normal when it exists; else on Preorder. Group's
    stored delivery_charge is the source of truth for the amount."""
    db.flush()
    normal = inventory_repo.get_section(db, group.id, "normal")
    preorder = inventory_repo.get_section(db, group.id, "preorder")

    group_delivery = Decimal(str(group.delivery_charge or 0))
    subtotal_total = Decimal("0")

    if normal is not None:
        n_subtotal = _section_items_subtotal(db, normal.id)
        normal.delivery_charge = group_delivery
        normal.total_price = n_subtotal + group_delivery
        db.add(normal)
        subtotal_total += n_subtotal

    if preorder is not None:
        p_subtotal = _section_items_subtotal(db, preorder.id)
        p_delivery = Decimal("0") if normal is not None else group_delivery
        preorder.delivery_charge = p_delivery
        preorder.total_price = p_subtotal + p_delivery
        db.add(preorder)
        subtotal_total += p_subtotal

    group.subtotal = subtotal_total
    group.total_price = subtotal_total + group_delivery
    db.add(group)


def _merge_item_into_normal(
    db: Session, normal_section: "models.Order", preorder_item: "models.OrderItem",
) -> None:
    """Move `preorder_item` into `normal_section`. If Normal already has
    an OrderItem for the same product_id, increment its quantity and
    delete the source item; otherwise reparent the source item's
    order_id."""
    if preorder_item.product_id is not None:
        existing = inventory_repo.find_item(db, normal_section.id, preorder_item.product_id)
        if existing is not None:
            existing.quantity = int(existing.quantity or 0) + int(preorder_item.quantity or 0)
            db.add(existing)
            db.delete(preorder_item)
            return
    preorder_item.order_id = normal_section.id
    db.add(preorder_item)


def _delete_section_if_empty(db: Session, section: "models.Order") -> None:
    db.flush()
    remaining = inventory_repo.count_items(db, section.id)
    if remaining == 0:
        db.delete(section)


def promote_preorders(db: Session, product_id) -> int:
    """FIFO promote of preorder lines after a stock refill.

    Walks preorder items for `product_id` oldest-first (group age, then
    item id). For each line that fits into current stock, picks one of
    three branches based on the parent group's state:

    1. Group has a Normal section that's still awaiting review (either
       awaiting_admin_review or awaiting_payment_correction) — merge
       the preorder line into the Normal section, reserve stock,
       recompute totals, delete the Preorder section if it ended up
       empty. The customer's order becomes fulfillable in one go.
    2. Group has NO Normal section AND group.normal_confirmed_at is
       null (100% preorder cart, no Normal ever) — create a fresh
       Normal section (status awaiting_admin_review) under the same
       group, move the line in, reserve stock, recompute totals.
    3. Group has NO Normal section AND normal_confirmed_at is set (a
       Normal was previously approved on this group) — legacy path.
       Flip the Preorder section's status from `preorder` to
       `awaiting_admin_review` so the owner can approve it as a
       standalone section, and reserve stock. The section stays a
       Preorder section by fulfillment type; only its workflow status
       moves.

    The FIRST line that doesn't fit STOPS the loop — no reach-past
    behavior; owner uses the manual Convert button to break FIFO.

    Returns count of promoted lines. Commits before returning.
    """
    if product_id is None:
        return 0
    locked = inventory_repo.get_product_for_update(db, product_id)
    if not locked:
        return 0

    rows = inventory_repo.preorder_lines_for_product(db, product_id)

    promoted = 0
    for preorder_section, item, group in rows:
        need = int(item.quantity or 0)
        if need <= 0:
            continue
        available = int(locked.stock or 0)
        if available < need:
            break

        normal_section = inventory_repo.get_section(db, group.id, "normal")

        merge_target = None
        if normal_section is not None and normal_section.status in (
            "awaiting_admin_review", "awaiting_payment_correction",
        ):
            merge_target = normal_section
        elif normal_section is None and group.normal_confirmed_at is None:
            merge_target = models.Order(
                page_id=group.page_id,
                group_id=group.id,
                section="normal",
                total_price=Decimal("0"),
                delivery_charge=Decimal("0"),
                status="awaiting_admin_review",
            )
            db.add(merge_target)
            db.flush()

        locked.stock = available - need
        if merge_target is not None:
            _merge_item_into_normal(db, merge_target, item)
            _delete_section_if_empty(db, preorder_section)
            _recompute_group_totals(db, group)
        else:
            preorder_section.status = "awaiting_admin_review"
            preorder_section.stock_held = True
            db.add(preorder_section)
        promoted += 1

    db.commit()
    return promoted


def release_reserved(db: Session, product_id, qty: int) -> None:
    """Return `qty` units to stock inside the caller's transaction. Used when
    a reserved order is rejected or cancelled. No-op for preorder lines
    (they never held stock)."""
    n = int(qty)
    if n <= 0 or product_id is None:
        return
    locked = inventory_repo.get_product_for_update(db, product_id)
    if not locked:
        return
    locked.stock = max(0, int(locked.stock or 0)) + n
    db.add(locked)


def get_inventory_snapshot(
    db: Session,
    page_id: str,
    limit: int = 100
) -> List[dict]:
    """Get current inventory snapshot (read-only, no locking).

    Returns list of products with current stock levels for this page.
    """
    products = inventory_repo.list_products_by_page(db, page_id, limit=limit)

    return [
        {
            "id": str(p.id),
            "product_name": p.product_name,
            "category": p.category,
            "stock": p.stock,
            "price": float(p.price) if p.price else 0,
        }
        for p in products
    ]


def update_stock_manually(
    db: Session,
    product_id: str,
    new_stock: int,
    reason: str = "manual_adjustment"
) -> Tuple[bool, str]:
    """Manual stock adjustment (administrative operation).

    Use cautiously - bypasses order flow. Suitable for:
      - Inventory corrections
      - Damage/loss adjustments
      - Return processing

    Returns: (success, message)
    """
    try:
        product = inventory_repo.get_product_for_update(db, product_id)

        if not product:
            return False, f"Product {product_id} not found"

        old_stock = product.stock
        old_version = product.version
        product.stock = new_stock
        product.version += 1  # Increment version for audit trail
        db.add(product)
        db.commit()

        msg = (
            f"{product.product_name}: stock adjusted {old_stock} → {new_stock} "
            f"(v{old_version} → v{product.version}, reason: {reason})"
        )
        logger.info(f"[INVENTORY] Manual adjustment: {msg}")

        return True, msg

    except Exception as e:
        db.rollback()
        msg = f"Manual stock update failed: {str(e)}"
        logger.warning(f"[INVENTORY] ROLLBACK: {msg}")
        return False, msg
