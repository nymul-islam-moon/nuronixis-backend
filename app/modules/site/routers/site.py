"""Website content endpoints: company details and the editable legal pages (the logo is a static frontend file).
Public reads for the website; admin-only writes (Admin → Settings)."""
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.core.rate_limiting import LOGIN_RATE_LIMIT, limiter
from app.modules.site.services import company_service, legal_service, meta_review_service
from app.schemas import CompanyUpdate, LegalPageUpdate

router = APIRouter(tags=["site"])
_ADMIN = auth.get_current_admin


@router.get("/api/site/branding", summary="Public website company details")
def get_branding(db: Session = Depends(get_db)):
    return ok({"company": company_service.get_company(db)}, "Branding retrieved.")


@router.get("/api/site/meta-review", include_in_schema=False)
@limiter.limit(LOGIN_RATE_LIMIT)
def meta_review_logins(request: Request):
    """The demo sign-ins for the /meta-review guide (no password). Hidden from the API docs."""
    return ok(meta_review_service.logins(), "Guide sign-ins.")


@router.put("/api/admin/site/company", summary="Update the company details shown on the website")
def update_company(data: CompanyUpdate, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(company_service.save_company(db, data.model_dump(exclude_unset=True)), "Company details saved.")


@router.get("/api/site/legal/{doc}", summary="Public legal page (privacy | terms)")
def get_legal_page(doc: str, db: Session = Depends(get_db)):
    return ok(legal_service.get_document(db, doc), "Legal page retrieved.")


@router.put("/api/admin/site/legal/{doc}", summary="Update a legal page (privacy | terms)")
def update_legal_page(doc: str, data: LegalPageUpdate,
                      admin: models.Admin = Depends(_ADMIN),
                      db: Session = Depends(get_db)):
    return ok(legal_service.save_document(db, doc, data.html, admin.email), "Legal page saved.")


@router.delete("/api/admin/site/legal/{doc}", summary="Go back to the built-in legal text (privacy | terms)")
def reset_legal_page(doc: str, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(legal_service.reset_document(db, doc), "Built-in text restored.")
