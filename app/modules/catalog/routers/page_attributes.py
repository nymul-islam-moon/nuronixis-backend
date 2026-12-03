"""Page owner: the attribute names they can use on a product's variants."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app import models
from app.core.api_response import ok
from app.core.auth import get_current_page
from app.core.database import get_db
from app.modules.catalog.services import attribute_service, variant_service

router = APIRouter(prefix="/api/page/attributes", tags=["page-attributes"])


@router.get("", summary="Attribute names available for variants")
def list_attributes(page: models.Page = Depends(get_current_page), db: Session = Depends(get_db)):
    return ok({"items": attribute_service.list_for_page(db), "max_variants": variant_service.MAX_VARIANTS},
              "Attributes retrieved.")
