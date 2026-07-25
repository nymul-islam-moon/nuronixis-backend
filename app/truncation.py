"""Data-wipe helpers backing the /page/truncate, /api/customer/truncate,
and /admin/truncate endpoints. Each wipes only *data owned by* the actor —
never the actor account itself, never their credentials, never their billing.

Kept in one place so the same delete order/table list is shared across the
three actor-level endpoints; drift would silently leave stray rows behind."""
from __future__ import annotations

from sqlalchemy import delete
from sqlalchemy.orm import Session

from app import models


def wipe_customer_data(db: Session, customer_id) -> dict[str, int]:
    """Delete every conversational/commerce row scoped to one customer.

    Preserves: customers row, pages rows + credentials, business_profile row,
    LLMSubscription/Payment billing history. Clears business_profile catalog
    summary fields (they auto-regenerate on next product upload).

    FK-safe order: children before parents.
    """
    counts: dict[str, int] = {}

    # 1. Grab all customer_profile ids so we can wipe their carts/orders even
    #    though carts/orders have no direct customer_id column.
    profile_ids = [
        row[0]
        for row in db.query(models.CustomerProfile.id)
        .filter(models.CustomerProfile.business_customer_id == customer_id)
        .all()
    ]

    if profile_ids:
        # 2. cart_items (via carts belonging to these profiles)
        cart_ids = [
            row[0]
            for row in db.query(models.Cart.id)
            .filter(models.Cart.customer_profile_id.in_(profile_ids))
            .all()
        ]
        if cart_ids:
            counts["cart_items"] = db.execute(
                delete(models.CartItem).where(models.CartItem.cart_id.in_(cart_ids))
            ).rowcount

        # 3. order_items (via orders belonging to these profiles)
        order_ids = [
            row[0]
            for row in db.query(models.Order.id)
            .filter(models.Order.customer_profile_id.in_(profile_ids))
            .all()
        ]
        if order_ids:
            counts["order_items"] = db.execute(
                delete(models.OrderItem).where(models.OrderItem.order_id.in_(order_ids))
            ).rowcount

        # 4. carts + orders (parents of the above)
        counts["carts"] = db.execute(
            delete(models.Cart).where(models.Cart.customer_profile_id.in_(profile_ids))
        ).rowcount
        counts["orders"] = db.execute(
            delete(models.Order).where(models.Order.customer_profile_id.in_(profile_ids))
        ).rowcount

    # 5. conversation_sessions + intent_cache — scoped by customer_id where available
    counts["conversation_sessions"] = db.execute(
        delete(models.ConversationSession).where(models.ConversationSession.customer_id == customer_id)
    ).rowcount

    # IntentCache has no direct customer_id column in the current schema, so we
    # can only fully wipe it at the admin level. Skip here.

    # 6. customer_profiles (end-users messaging the shop)
    counts["customer_profiles"] = db.execute(
        delete(models.CustomerProfile).where(models.CustomerProfile.business_customer_id == customer_id)
    ).rowcount

    # 7. upload_jobs (audit records of past uploads)
    counts["upload_jobs"] = db.execute(
        delete(models.UploadJob).where(models.UploadJob.customer_id == customer_id)
    ).rowcount

    # 8. products (parent for cart_items/order_items already deleted above)
    counts["products"] = db.execute(
        delete(models.Product).where(models.Product.customer_id == customer_id)
    ).rowcount

    # 9. Clear catalog_summary on every business_profile belonging to this
    #    customer's pages. Keep address/hours/policy/etc. — those are shop
    #    setup, not data. Summaries regenerate on the next product upload.
    page_ids = [
        row[0]
        for row in db.query(models.Page.id)
        .filter(models.Page.customer_id == customer_id)
        .all()
    ]
    if page_ids:
        cleared = (
            db.query(models.BusinessProfile)
            .filter(models.BusinessProfile.page_id.in_(page_ids))
            .update(
                {
                    models.BusinessProfile.catalog_summary_bn: None,
                    models.BusinessProfile.catalog_summary_en: None,
                },
                synchronize_session=False,
            )
        )
        counts["business_profiles_catalog_cleared"] = cleared

    db.commit()
    return counts


def wipe_all_data(db: Session) -> dict[str, int]:
    """Global wipe of conversational/commerce data across every customer.
    Same preservation rules as wipe_customer_data, but unfiltered.
    Also clears the shared intent_cache (accessible only at admin scope)."""
    counts: dict[str, int] = {}

    counts["cart_items"] = db.execute(delete(models.CartItem)).rowcount
    counts["order_items"] = db.execute(delete(models.OrderItem)).rowcount
    counts["carts"] = db.execute(delete(models.Cart)).rowcount
    counts["orders"] = db.execute(delete(models.Order)).rowcount
    counts["conversation_sessions"] = db.execute(delete(models.ConversationSession)).rowcount
    counts["intent_cache"] = db.execute(delete(models.IntentCache)).rowcount
    counts["customer_profiles"] = db.execute(delete(models.CustomerProfile)).rowcount
    counts["upload_jobs"] = db.execute(delete(models.UploadJob)).rowcount
    counts["products"] = db.execute(delete(models.Product)).rowcount

    counts["business_profiles_catalog_cleared"] = (
        db.query(models.BusinessProfile).update(
            {
                models.BusinessProfile.catalog_summary_bn: None,
                models.BusinessProfile.catalog_summary_en: None,
            },
            synchronize_session=False,
        )
    )

    db.commit()
    return counts
