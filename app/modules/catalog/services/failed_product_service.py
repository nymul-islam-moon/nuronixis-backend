"""Recording a product that failed on our side."""
import logging

from sqlalchemy.orm import Session

from app import models
from app.modules.admin.services import notification_service
from app.modules.billing.services import page_account_service
from app.modules.catalog.repositories import failed_product_repo

logger = logging.getLogger(__name__)


def record(db: Session, page_id, **fields) -> models.FailedProduct:
    """Save the failure, and give the merchant the product slot back: the upload spent one, and the product
    failed on our side (a system fault, not their mistake)."""
    fp = failed_product_repo.create(db, page_id, **fields)
    page_account_service.refund_product_slot(db, page_id, ref_id=fp.id)
    _notify(db, page_id, fp)
    return fp


# ── The super admin's notice: one line per Page, resolved when its failed list is empty ───────────

def _key(page_id) -> str:
    return f"failed:{page_id}"


def _notify(db: Session, page_id, fp: models.FailedProduct) -> None:
    from app.modules.pages.services import page_service   # noqa: PLC0415 — pages imports catalog at load time
    try:
        count = failed_product_repo.count_for_page(db, page_id)
        page = page_service.get_page(db, page_id)
    except Exception:  # noqa: BLE001 — a notice never breaks the failure record itself
        return
    if page is None:
        return
    name = page.page_name or page.page_username
    notification_service.raise_notice(
        db, notification_service.ADMIN, kind="products_failed", category="products", severity="warning",
        label="Products failed", title=f"{name} · {count} product{'s' if count != 1 else ''} failed",
        body=f"Last: {fp.product_name} — {fp.reason}"[:300],
        link=f"/admin/page-accounts?page={page_id}", page=page, dedupe_key=_key(page_id),
        details={"Failed": count, "Last product": fp.product_name, "Stage": fp.stage,
                 "Reason": (fp.reason or "")[:300], "Can retry": "yes" if fp.can_retry else "no"})


def after_removed(db: Session, page_id) -> None:
    """A failed row was deleted or the list cleared: resolve the notice when nothing is left."""
    if failed_product_repo.count_for_page(db, page_id) == 0:
        notification_service.resolve(db, notification_service.ADMIN, _key(page_id), "Failed list cleared")
