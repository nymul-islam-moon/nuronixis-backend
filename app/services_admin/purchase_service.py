"""Records SKU purchases (server access, product pack, message pack) and updates
the page_account counters accordingly. Every purchase enforces the master-plan
rules R4 (message pack requires products) and R5 (product pack requires server)."""
import uuid
import logging
from datetime import datetime, timedelta
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models
from app.repositories import (
    page_account_repo, purchase_repo, page_repo,
    server_tier_repo, product_pack_repo, message_pack_repo,
)
from app.schemas_admin import PurchaseCreate
from app.services_admin.page_account_service import refresh_status
from app.system_log import system_log

logger = logging.getLogger(__name__)


def _get_page_or_404(db: Session, page_id: uuid.UUID) -> models.Page:
    p = page_repo.get_by_id(db, page_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    return p


def record_purchase(db: Session, page_id: uuid.UUID, data: PurchaseCreate) -> models.Purchase:
    page = _get_page_or_404(db, page_id)
    logger.info(f"[PURCHASE] Attempting {data.sku_type} purchase for page {page_id}")

    # G1 — Meta connection gate: must connect Meta before buying any SKU
    if not page.is_meta_connected:
        error_msg = "GATE_G1_FAILED: Meta not connected. Must connect Meta before purchasing."
        logger.warning(f"[PURCHASE] {error_msg} page_id={page_id} sku_type={data.sku_type}")
        system_log("purchase_failed", page_id=str(page_id), sku_type=data.sku_type,
                   reason="meta_not_connected", detail="Gate G1 failed")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg)

    logger.info(f"[PURCHASE] ✓ Gate G1 passed (Meta connected) for page {page_id}")
    acc = page_account_repo.get_or_create(db, page_id)
    refresh_status(acc)

    granted_slots = 0
    granted_messages = 0
    granted_days = 0

    if data.sku_type == "server_access":
        tier = server_tier_repo.get_by_id(db, data.sku_ref_id)
        if not tier or not tier.is_active:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Server access tier not found or inactive")
        granted_days = tier.duration_days
        # Extend the current paid_until (or start from now if lapsed / never paid)
        base = acc.server_paid_until if (acc.server_paid_until and acc.server_paid_until > datetime.utcnow()) else datetime.utcnow()
        acc.server_paid_until = base + timedelta(days=granted_days)
        acc.server_tier_id = tier.id
        acc.server_status = "active"
        # Moving from "new" or lapsed_but_had_catalog → active
        if acc.catalog_status in ("new", "access_lapsed", "deleted"):
            acc.catalog_status = "active" if acc.product_slots_used > 0 else "new"

    elif data.sku_type == "product_pack":
        # R5 — server access must be current
        if acc.server_status != "active":
            error_msg = f"GATE_R5_FAILED: Server access not active (status={acc.server_status}). Must buy server tier first."
            logger.warning(f"[PURCHASE] {error_msg} page_id={page_id}")
            system_log("purchase_failed", page_id=str(page_id), sku_type="product_pack",
                       reason="server_not_active", server_status=acc.server_status)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg)

        logger.info(f"[PURCHASE] ✓ Gate R5 passed (Server active) for page {page_id}")
        pack = product_pack_repo.get_by_id(db, data.sku_ref_id)
        if not pack or not pack.is_active:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Product pack not found or inactive")
        # Do not let purchases exceed the tier's catalog_max
        tier = acc.server_tier
        new_total = acc.product_slots_purchased + pack.product_slots
        if tier and new_total > tier.catalog_max:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(f"This purchase would exceed the tier's catalog max "
                        f"({tier.catalog_max}). You already have {acc.product_slots_purchased} slots."),
            )
        acc.product_slots_purchased += pack.product_slots
        granted_slots = pack.product_slots
        if acc.catalog_status == "new":
            acc.catalog_status = "active"

    elif data.sku_type == "message_pack":
        # R5 only (server active). R4 was previously "must have products
        # uploaded first" — dropped so merchants can buy all three SKUs
        # upfront (server + product pack + message pack) before touching
        # a single upload. The message balance simply sits until the
        # merchant is ready to use it; the messenger webhook's product-
        # count gate keeps the bot silent in the meantime.
        if acc.server_status != "active":
            error_msg = f"GATE_R5_FAILED: Server access not active (status={acc.server_status}). Must buy server tier first."
            logger.warning(f"[PURCHASE] {error_msg} page_id={page_id}")
            system_log("purchase_failed", page_id=str(page_id), sku_type="message_pack",
                       reason="server_not_active", server_status=acc.server_status)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg)

        logger.info(f"[PURCHASE] ✓ Gate R5 passed (Server active) for page {page_id}")
        pack = message_pack_repo.get_by_id(db, data.sku_ref_id)
        if not pack or not pack.is_active:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Message pack not found or inactive")
        acc.messages_remaining += pack.messages
        granted_messages = pack.messages
        # R6 — stacking. Reactivate if we were depleted.
        if acc.messages_depleted_at is not None:
            acc.messages_depleted_at = None
        if acc.catalog_status == "messages_depleted":
            acc.catalog_status = "active"

    else:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Unknown sku_type")

    purchase = models.Purchase(
        page_id=page_id,
        sku_type=data.sku_type,
        sku_ref_id=data.sku_ref_id,
        amount_paid_cents=data.amount_paid_cents,
        payment_method=data.payment_method,
        payment_ref=data.payment_ref,
        payment_note=data.payment_note,
        granted_product_slots=granted_slots,
        granted_messages=granted_messages,
        granted_server_days=granted_days,
    )
    purchase = purchase_repo.create(db, purchase)
    logger.info(f"[PURCHASE] ✓ SUCCESS: {data.sku_type} purchase recorded for page {page_id}. "
                f"slots={granted_slots} messages={granted_messages} days={granted_days}")
    return purchase


def list_purchases(db: Session, page_id: uuid.UUID, offset: int, limit: int):
    _get_page_or_404(db, page_id)
    return (purchase_repo.list_for_page(db, page_id, offset, limit),
            purchase_repo.count_for_page(db, page_id))
