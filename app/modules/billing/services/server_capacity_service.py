"""Server capacity math (Phase 1 — Server Settings).

The system runs on a single server (single-server design; multi-server is a
future phase). Every subscription plan's product limit ultimately has to fit
on that one server's disk, so this module turns "server size in GB" into
"how many product rows that actually holds," and turns "how many product
slots are currently allocated to live pages" into "how much room is left."

Per-product footprint derivation (kept as a named constant, not re-derived at
request time, so capacity numbers don't drift if the schema changes without
updating this file):

  Product row (models.Product), worst-case-ish typical usage:
    - text fields (product_name/category/description/post_link + the three
      identity_text/semantic_text/full_text mirrors)        ~22 KB
    - enriched_metadata JSONB + product_type_synonyms array  ~1.5 KB
    - 3 pgvector columns, 1536 dims * 4 bytes + header each   ~18 KB
    - Postgres row/tuple overhead                             ~0.03 KB
  Raw row  ≈ 42 KB
  + index overhead (GIN on attributes/synonyms, btree on category, the
    vector ANN index) — conservatively ~100% of row size       -> ~85 KB
  + 20% operational safety margin (WAL, vacuum bloat, etc.)     -> ~51 KB

Rounded to a clean, slightly conservative number so capacity estimates stay
on the safe side (better to under-promise capacity than oversell the disk).
"""
import uuid
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.orm import Session

from app import models
from app.core.settings import settings

# KB per product row, storage + index + safety margin included (see docstring).
PER_PRODUCT_KB = 55.0

GB_TO_KB = 1024 * 1024

# States that still occupy allocated capacity on the server. A page whose
# subscription is INACTIVE (never assigned / fully lapsed+wiped) or whose
# catalog_status is DELETED no longer holds its product_slots_purchased
# against the server — everything else (active/halted/grace) does, because
# the rows are still physically on disk until hard-delete runs.
_OCCUPYING_STATES = {"active", "halted", "grace"}


@dataclass
class ServerConfig:
    name: str
    size_gb: float
    price_bdt: int
    duration_days: int


@dataclass
class ServerCapacity:
    configured: bool
    server: Optional[ServerConfig]
    total_product_capacity: int      # how many product rows the disk can hold
    allocated_product_slots: int     # sum of product_slots_purchased on occupying pages
    remaining_product_capacity: int  # total - allocated (floored at 0)
    cost_per_gb_bdt: float
    cost_per_product_bdt: float      # storage-only cost of one product slot


def get_server_config(db: Session) -> Optional[ServerConfig]:
    """Server specs come from .env now (SERVER_NAME/SERVER_SIZE_GB/
    SERVER_PRICE_BDT/SERVER_DURATION_DAYS — see app.core.settings), read
    once at process start. server_fully_configured requires all three
    numeric values (not just SERVER_CORES, which alone is enough for the
    worker room — see settings.server_configured). The `db` param is kept
    so every caller in this module doesn't need to change — capacity math
    elsewhere in this file still takes a Session for the actual
    PageAccount queries, this function just no longer needs it itself."""
    if not settings.server_fully_configured:
        return None
    return ServerConfig(
        name=settings.SERVER_NAME,
        size_gb=settings.SERVER_SIZE_GB,
        price_bdt=settings.SERVER_PRICE_BDT,
        duration_days=settings.SERVER_DURATION_DAYS,
    )


def _allocated_product_slots(db: Session, exclude_page_id: Optional[uuid.UUID] = None) -> int:
    q = (
        db.query(models.PageAccount.product_slots_purchased)
        .filter(models.PageAccount.subscription_state.in_(_OCCUPYING_STATES))
        .filter(models.PageAccount.catalog_status != "deleted")
    )
    if exclude_page_id is not None:
        q = q.filter(models.PageAccount.page_id != exclude_page_id)
    return sum(r[0] or 0 for r in q.all())


def get_capacity(db: Session, exclude_page_id: Optional[uuid.UUID] = None) -> ServerCapacity:
    """exclude_page_id — when checking capacity for a page that's being
    RE-assigned (already has an allocation), exclude its current allocation
    from the "already used" count first, so re-assigning the same page to
    the same-sized (or smaller) plan never looks like it's over capacity."""
    server = get_server_config(db)
    if server is None:
        return ServerCapacity(
            configured=False, server=None,
            total_product_capacity=0, allocated_product_slots=0,
            remaining_product_capacity=0, cost_per_gb_bdt=0.0, cost_per_product_bdt=0.0,
        )

    total_kb = server.size_gb * GB_TO_KB
    total_capacity = int(total_kb // PER_PRODUCT_KB)
    allocated = _allocated_product_slots(db, exclude_page_id=exclude_page_id)
    remaining = max(0, total_capacity - allocated)

    cost_per_gb = server.price_bdt / server.size_gb if server.size_gb else 0.0
    cost_per_product = (PER_PRODUCT_KB / GB_TO_KB) * cost_per_gb

    return ServerCapacity(
        configured=True, server=server,
        total_product_capacity=total_capacity,
        allocated_product_slots=allocated,
        remaining_product_capacity=remaining,
        cost_per_gb_bdt=round(cost_per_gb, 4),
        cost_per_product_bdt=round(cost_per_product, 6),
    )


def capacity_for_plan(db: Session, max_products: int, exclude_page_id: Optional[uuid.UUID] = None) -> dict:
    """How many more instances of a plan with this max_products can be
    activated right now, given current remaining capacity. Used to drive the
    live green/red status shown against each BundlePack (Phase 3)."""
    cap = get_capacity(db, exclude_page_id=exclude_page_id)
    if not cap.configured:
        return {"configured": False, "activatable_now": 0, "blocked": True,
                "message": "No server configured yet — set up Server Settings first."}
    if max_products <= 0:
        # messages-only plan — doesn't consume product capacity at all.
        return {"configured": True, "activatable_now": None, "blocked": False, "message": None}

    activatable = cap.remaining_product_capacity // max_products
    blocked = activatable <= 0
    message = None
    if blocked:
        message = (
            f"Server limit reached — {cap.remaining_product_capacity} product slots left, "
            f"this plan needs {max_products}. Increase server size in Settings to activate more."
        )
    return {
        "configured": True,
        "activatable_now": int(activatable),
        "blocked": blocked,
        "message": message,
    }


def assert_capacity_for_assignment(db: Session, page_id: uuid.UUID, max_products: int) -> None:
    """Hard gate for the actual assignment endpoint (not just the list-view
    status). Raises 409 if assigning this plan to this page would exceed the
    server's remaining product capacity. exclude_page_id=page_id so
    re-assigning a page already on a plan of the same/smaller size never
    false-positives as over capacity."""
    if max_products <= 0:
        return  # messages-only plan — no product capacity consumed
    status_ = capacity_for_plan(db, max_products, exclude_page_id=page_id)
    if not status_["configured"]:
        from fastapi import HTTPException, status as http_status
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="No server configured yet — set up Server Settings before assigning plans with product slots.",
        )
    if status_["blocked"]:
        from fastapi import HTTPException, status as http_status
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=status_["message"])


def assert_capacity_for_topup(db: Session, page_id: uuid.UUID, additional_product_slots: int) -> None:
    """Hard gate for top-ups (adds to a page's current allocation instead of
    replacing it — assert_capacity_for_assignment's math doesn't fit here).
    Raises 409 if adding these slots would push the page's own total past
    the server's remaining capacity."""
    if additional_product_slots <= 0:
        return
    cap = get_capacity(db, exclude_page_id=page_id)
    if not cap.configured:
        from fastapi import HTTPException, status as http_status
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="No server configured yet — set up Server Settings before topping up product slots.",
        )
    if additional_product_slots > cap.remaining_product_capacity:
        from fastapi import HTTPException, status as http_status
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=(
                f"Server limit reached — {cap.remaining_product_capacity} product slots left, "
                f"this top-up needs {additional_product_slots}. Increase server size in Settings first."
            ),
        )
