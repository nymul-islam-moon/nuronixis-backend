"""Recording a product that failed on our side."""
import logging

from sqlalchemy.orm import Session

from app import models
from app.modules.billing.services import page_account_service
from app.modules.catalog.repositories import failed_product_repo

logger = logging.getLogger(__name__)


def record(db: Session, page_id, **fields) -> models.FailedProduct:
    """Save the failure, and give the merchant the product slot back: the upload spent one, and the product
    failed on our side (a system fault, not their mistake)."""
    fp = failed_product_repo.create(db, page_id, **fields)
    page_account_service.refund_product_slot(db, page_id, ref_id=fp.id)
    return fp
