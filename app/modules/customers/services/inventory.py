"""Transactional Inventory Management with Optimistic Locking.

Implements ACID-compliant stock deduction using PostgreSQL:
  - Optimistic locking: Version-based conflict detection (no row locks)
  - Automatic retry: Up to 3 retries with randomized backoff (10-50ms)
  - Conflict detection: Distinguish between conflicts and insufficient stock
  - Rollback on failure: Clean abort if stock insufficient or conflicts exceed retries

Entry Points:
  validate_and_deduct_stock_optimistic() → Core transactional engine (optimistic locking)
  validate_and_deduct_stock() → Legacy pessimistic locking (deprecated, kept for compatibility)
  check_stock_availability() → Read-only stock checks
"""

from typing import Optional, List, Tuple
from decimal import Decimal
import random
import time

from sqlalchemy.orm import Session

from app import models
from app.modules.customers.repositories import inventory_repo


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
    """Reserve stock for one line item inside the caller's open transaction.

    Locks the product row with SELECT ... FOR UPDATE, decrements stock by
    the reservable portion, and returns (normal_qty, preorder_qty) — the
    caller writes two OrderItem rows when preorder_qty > 0.

    Does NOT commit; the caller owns transaction scope so the reservation
    and Order/OrderItem inserts land atomically. If the caller rolls back,
    the stock decrement is undone with everything else.

    Raises ShortStockError when backorder is off and requested exceeds
    available — no stock is touched in that case.
    """
    qty = int(requested_qty)
    if qty <= 0:
        return 0, 0

    locked = inventory_repo.get_product_for_update(db, product_id)
    if not locked:
        raise ShortStockError(product_id, "Unknown product", 0, qty)

    # Unmanaged product (stock never set) → unlimited: don't reserve or split.
    if locked.stock is None:
        return qty, 0

    available = max(0, int(locked.stock or 0))
    if qty <= available:
        locked.stock = available - qty
        db.add(locked)
        return qty, 0

    if not backorder_enabled:
        raise ShortStockError(product_id, locked.product_name, available, qty)

    # Backorder on + short: reserve what's available, preorder the excess.
    if available > 0:
        locked.stock = 0
        db.add(locked)
    return available, qty - available


def promote_preorders(db: Session, product_id) -> int:
    """Strict-FIFO promote of preorder lines after a stock refill.

    Walks the queue oldest→newest. If the head line fits into current stock,
    reserve it (decrement + flip to 'normal') and continue to the next head.
    The FIRST line that doesn't fit STOPS the loop — never reach past a
    non-fitting head to serve a smaller line behind it. Owner uses the manual
    Convert button in the Preorders page to break FIFO on purpose.
    Returns the count of promoted lines. Commits before returning.
    """
    if product_id is None:
        return 0
    locked = inventory_repo.get_product_for_update(db, product_id)
    if not locked:
        return 0
    rows = (
        db.query(models.Order, models.OrderItem)
        .join(models.OrderItem, models.OrderItem.order_id == models.Order.id)
        .filter(
            models.Order.status == "preorder",
            models.OrderItem.product_id == product_id,
        )
        .order_by(models.Order.created_at.asc(), models.OrderItem.id.asc())
        .all()
    )
    promoted = 0
    for order, item in rows:
        need = int(item.quantity or 0)
        if need <= 0:
            continue
        available = int(locked.stock or 0)
        if available < need:
            break
        locked.stock = available - need
        order.status = "awaiting_admin_review"
        db.add(locked)
        db.add(order)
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


def check_stock_availability(
    db: Session,
    product_id: str,
    required_quantity: int
) -> Tuple[bool, int, str]:
    """Read-only stock check (no locking).

    Returns: (is_available, current_stock, message)
    """
    try:
        product = inventory_repo.get_product(db, product_id)

        if not product:
            return False, 0, f"Product {product_id} not found"

        is_available = product.stock >= required_quantity
        message = (
            f"Stock available: {product.stock} >= {required_quantity}"
            if is_available
            else f"Insufficient stock: {product.stock} < {required_quantity}"
        )

        return is_available, product.stock, message
    except Exception as e:
        return False, 0, f"Stock check error: {str(e)}"


def validate_and_deduct_stock_optimistic(
    db: Session,
    product_id: str,
    order_quantity: int,
    order_id: Optional[int] = None,
    max_retries: int = 3
) -> Tuple[bool, str, Optional[int]]:
    """Atomically validate and deduct stock using OPTIMISTIC locking.

    Optimistic locking approach:
      1. READ: Fetch current stock and version (no lock)
      2. ATTEMPT: UPDATE with version check → UPDATE ... WHERE id = ? AND version = ?
      3. CONFLICT CHECK: If 0 rows affected, a conflict occurred → retry
      4. STOCK CHECK: If stock < order_quantity, return insufficient immediately (don't retry)
      5. RETRY LOGIC: Retry up to max_retries times with randomized backoff (10-50ms)

    Returns: (success, message, remaining_stock)
      - success=True, remaining_stock set: Stock deducted successfully
      - success=False, message with "conflict": Too many concurrent updates, retry later
      - success=False, message with "Insufficient": Not enough stock (don't retry)
    """
    for attempt in range(max_retries):
        try:
            # Step 1: Read current stock and version (NO LOCK)
            product = inventory_repo.get_product(db, product_id)

            if not product:
                db.rollback()
                msg = f"Product {product_id} not found"
                print(f"[INVENTORY] {msg}", flush=True)
                return False, msg, None

            current_stock = product.stock
            current_version = product.version

            # Step 2: Check stock availability BEFORE attempting update
            if current_stock < order_quantity:
                db.rollback()
                msg = (
                    f"Insufficient stock for {product.product_name}. "
                    f"Available: {current_stock}, Requested: {order_quantity}"
                )
                print(f"[INVENTORY] Stock check FAILED (no retry): {msg}", flush=True)
                return False, msg, current_stock

            # Step 3: Attempt optimistic update with version check
            rows_updated = inventory_repo.update_stock_with_version(
                db,
                product_id=product_id,
                expected_version=current_version,
                new_stock=current_stock - order_quantity,
                new_version=current_version + 1,
            )
            db.commit()

            # Step 4: Check if update succeeded
            if rows_updated == 1:
                msg = (
                    f"Stock deducted for {product.product_name}: "
                    f"{current_stock} → {current_stock - order_quantity} (v{current_version} → v{current_version + 1})"
                )
                print(f"[INVENTORY] Stock deduction SUCCESS: {msg}", flush=True)
                return True, msg, current_stock - order_quantity

            # Step 5: Conflict detected (rows_updated == 0)
            # This means version was stale due to concurrent update
            print(f"[INVENTORY] Conflict detected (v{current_version}), retry {attempt + 1}/{max_retries}", flush=True)
            db.rollback()

            # Randomized backoff: 10-50ms
            if attempt < max_retries - 1:
                backoff_ms = random.randint(10, 50)
                time.sleep(backoff_ms / 1000.0)

        except Exception as e:
            db.rollback()
            msg = f"Stock deduction transaction failed: {str(e)}"
            print(f"[INVENTORY] ROLLBACK: {msg}", flush=True)
            return False, msg, None

    # All retries exhausted
    msg = (
        f"Stock deduction failed after {max_retries} retries due to high contention. "
        f"Please retry your order."
    )
    print(f"[INVENTORY] CONFLICT (retries exhausted): {msg}", flush=True)
    return False, msg, None


def validate_and_deduct_batch_optimistic(
    db: Session,
    items: List[Tuple[str, int]],
    max_retries: int = 3
) -> Tuple[bool, List[str], int]:
    """Atomically validate and deduct stock for multiple items using OPTIMISTIC locking.

    Implements all-or-nothing semantics: if ANY item fails (after retries), entire transaction rolls back.

    Args:
      items: List of (product_id, order_quantity) tuples
      max_retries: Maximum retry attempts per item

    Returns: (all_success, messages, failed_item_index_or_-1)
    """
    messages = []

    for attempt in range(max_retries):
        try:
            # Step 1: Read all products and check versions (NO LOCKS)
            sorted_items = sorted(items, key=lambda x: x[0])
            product_data = {}

            for product_id, qty in sorted_items:
                product = inventory_repo.get_product(db, product_id)

                if not product:
                    db.rollback()
                    msg = f"[Item {product_id}] Product not found"
                    messages.append(msg)
                    print(msg, flush=True)
                    return False, messages, -1

                product_data[product_id] = {
                    "product": product,
                    "qty": qty,
                    "current_stock": product.stock,
                    "current_version": product.version
                }

            # Step 2: Validate stock for ALL items (no lock)
            for idx, (product_id, qty) in enumerate(sorted_items):
                data = product_data[product_id]
                if data["current_stock"] < qty:
                    db.rollback()
                    msg = (
                        f"[Item {idx}] {data['product'].product_name}: "
                        f"insufficient stock ({data['current_stock']} < {qty})"
                    )
                    messages.append(msg)
                    print(f"[INVENTORY] Validation FAILED (no retry): {msg}", flush=True)
                    return False, messages, idx

            # Step 3: Attempt optimistic updates for ALL items
            all_succeeded = True
            for product_id, qty in sorted_items:
                data = product_data[product_id]
                rows_updated = inventory_repo.update_stock_with_version(
                    db,
                    product_id=product_id,
                    expected_version=data["current_version"],
                    new_stock=data["current_stock"] - qty,
                    new_version=data["current_version"] + 1,
                )

                if rows_updated != 1:
                    all_succeeded = False
                    break

            db.commit()

            # Step 4: Check if all updates succeeded
            if all_succeeded:
                for product_id, qty in sorted_items:
                    data = product_data[product_id]
                    msg = (
                        f"[{data['product'].product_name}] Deducted {qty} units "
                        f"(v{data['current_version']} → v{data['current_version'] + 1})"
                    )
                    messages.append(msg)
                    print(f"[INVENTORY] {msg}", flush=True)

                print(f"[INVENTORY] Batch deduction SUCCESS: {len(items)} items processed", flush=True)
                return True, messages, -1

            # Step 5: Conflict detected on at least one item, retry
            print(f"[INVENTORY] Conflict detected, retry {attempt + 1}/{max_retries}", flush=True)
            db.rollback()

            if attempt < max_retries - 1:
                backoff_ms = random.randint(10, 50)
                time.sleep(backoff_ms / 1000.0)

        except Exception as e:
            db.rollback()
            msg = f"Batch deduction transaction failed: {str(e)}"
            messages.append(msg)
            print(f"[INVENTORY] ROLLBACK: {msg}", flush=True)
            return False, messages, -1

    # All retries exhausted
    msg = (
        f"Batch deduction failed after {max_retries} retries due to high contention. "
        f"Please retry your order."
    )
    messages.append(msg)
    print(f"[INVENTORY] CONFLICT (retries exhausted): {msg}", flush=True)
    return False, messages, -1


def validate_and_deduct_stock(
    db: Session,
    product_id: str,
    order_quantity: int,
    order_id: Optional[int] = None
) -> Tuple[bool, str, Optional[int]]:
    """DEPRECATED: Pessimistic locking implementation (kept for backward compatibility).

    Use validate_and_deduct_stock_optimistic() instead for better concurrency.

    ACID Transaction Block:
      1. BEGIN TRANSACTION
      2. SELECT stock FROM products WHERE id = ? FOR UPDATE  (exclusive lock)
      3. Validate: IF stock < order_quantity → ROLLBACK (abort)
      4. Deduct: UPDATE products SET stock = stock - ? WHERE id = ?
      5. COMMIT or ROLLBACK

    Returns: (success, message, remaining_stock)
    """
    try:
        # Acquire exclusive row-level lock
        print(f"[INVENTORY] Acquiring lock for product {product_id}", flush=True)

        locked_product = inventory_repo.get_product_for_update(db, product_id)

        if not locked_product:
            db.rollback()
            msg = f"Product {product_id} not found (lock acquisition failed)"
            print(f"[INVENTORY] {msg}", flush=True)
            return False, msg, None

        current_stock = locked_product.stock

        # Validate stock availability
        if current_stock < order_quantity:
            db.rollback()
            msg = (
                f"Insufficient stock for {locked_product.product_name}. "
                f"Available: {current_stock}, Requested: {order_quantity}"
            )
            print(f"[INVENTORY] Stock validation FAILED: {msg}", flush=True)
            return False, msg, current_stock

        # Deduct stock (atomic within lock scope)
        locked_product.stock = current_stock - order_quantity
        db.add(locked_product)
        db.commit()

        msg = (
            f"Stock deducted for {locked_product.product_name}: "
            f"{current_stock} → {locked_product.stock}"
        )
        print(f"[INVENTORY] Stock deduction SUCCESS: {msg}", flush=True)

        return True, msg, locked_product.stock

    except Exception as e:
        db.rollback()
        msg = f"Stock deduction transaction failed: {str(e)}"
        print(f"[INVENTORY] ROLLBACK: {msg}", flush=True)
        return False, msg, None


def validate_and_deduct_batch(
    db: Session,
    items: List[Tuple[str, int]]
) -> Tuple[bool, List[str], int]:
    """DEPRECATED: Pessimistic locking batch deduction (kept for backward compatibility).

    Use validate_and_deduct_batch_optimistic() instead for better concurrency.

    Atomically validate and deduct stock for multiple items.
    Implements all-or-nothing semantics: if ANY item fails, entire transaction rolls back.

    Args:
      items: List of (product_id, order_quantity) tuples

    Returns: (all_success, messages, failed_item_index_or_-1)
    """
    messages = []

    try:
        # Acquire locks for ALL items first (ordered by product_id to prevent deadlock)
        sorted_items = sorted(items, key=lambda x: x[0])

        print(f"[INVENTORY] Acquiring locks for {len(sorted_items)} items (batch mode)", flush=True)

        locked_products = {}
        for product_id, qty in sorted_items:
            locked = inventory_repo.get_product_for_update(db, product_id)

            if not locked:
                db.rollback()
                msg = f"[Item {product_id}] Product not found"
                messages.append(msg)
                print(msg, flush=True)
                return False, messages, -1

            locked_products[product_id] = (locked, qty)

        # Validate stock for ALL items
        for idx, (product_id, qty) in enumerate(sorted_items):
            product, _ = locked_products[product_id]

            if product.stock < qty:
                db.rollback()
                msg = (
                    f"[Item {idx}] {product.product_name}: "
                    f"insufficient stock ({product.stock} < {qty})"
                )
                messages.append(msg)
                print(f"[INVENTORY] Validation FAILED: {msg}", flush=True)
                return False, messages, idx

        # Deduct stock for ALL items
        for product_id, qty in sorted_items:
            product, _ = locked_products[product_id]
            product.stock -= qty
            db.add(product)

        db.commit()

        for product_id, qty in sorted_items:
            product, _ = locked_products[product_id]
            msg = f"[{product.product_name}] Deducted {qty} units"
            messages.append(msg)
            print(f"[INVENTORY] {msg}", flush=True)

        print(f"[INVENTORY] Batch deduction SUCCESS: {len(items)} items processed", flush=True)
        return True, messages, -1

    except Exception as e:
        db.rollback()
        msg = f"Batch deduction transaction failed: {str(e)}"
        messages.append(msg)
        print(f"[INVENTORY] ROLLBACK: {msg}", flush=True)
        return False, messages, -1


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
        print(f"[INVENTORY] Manual adjustment: {msg}", flush=True)

        return True, msg

    except Exception as e:
        db.rollback()
        msg = f"Manual stock update failed: {str(e)}"
        print(f"[INVENTORY] ROLLBACK: {msg}", flush=True)
        return False, msg
