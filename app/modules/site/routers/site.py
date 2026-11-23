"""Website content endpoints: company details and the editable legal pages (the logo is a static frontend file).
Public reads for the website; admin-only writes (Admin → Settings)."""
from fastapi import APIRouter, Depends, File, Request, UploadFile
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.core.rate_limiting import LOGIN_RATE_LIMIT, limiter
import uuid
from typing import Optional

from pydantic import BaseModel

from app.modules.site.services import company_service, faq_service, legal_service, journey_service, meta_review_service, offer_service, review_service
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


# ── Home page content (FAQ) ───────────────────────────────────────────────────────────

class FaqIn(BaseModel):
    question_en: Optional[str] = None
    answer_en: Optional[str] = None
    question_bn: Optional[str] = None
    answer_bn: Optional[str] = None
    is_active: Optional[bool] = None


class FaqOrder(BaseModel):
    ids: list[uuid.UUID]


@router.get("/api/site/home", summary="Public home page content: the FAQ, the published shop reviews, the welcome offer")
def home_content(db: Session = Depends(get_db)):
    return ok({"faqs": faq_service.public_list(db), "reviews": review_service.public_list(db),
               "offer": offer_service.public(db)}, "Home page content.")


@router.get("/api/admin/site/faqs", summary="Every FAQ question (active and hidden)")
def list_faqs(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(faq_service.admin_list(db), "FAQ retrieved.")


@router.post("/api/admin/site/faqs", summary="Add a FAQ question")
def create_faq(data: FaqIn, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(faq_service.create(db, data.model_dump()), "Question added.")


@router.put("/api/admin/site/faqs/{faq_id}", summary="Edit a FAQ question")
def update_faq(faq_id: uuid.UUID, data: FaqIn, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(faq_service.update(db, faq_id, data.model_dump()), "Question saved.")


@router.delete("/api/admin/site/faqs/{faq_id}", summary="Delete a FAQ question")
def delete_faq(faq_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    faq_service.delete(db, faq_id)
    return ok(None, "Question deleted.")


@router.post("/api/admin/site/faqs/order", summary="Change the order of the FAQ questions")
def reorder_faqs(data: FaqOrder, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(faq_service.reorder(db, data.ids), "Order saved.")


# ── Shop reviews ──────────────────────────────────────────────────────────────────────

class ReviewIn(BaseModel):
    stars: int
    text: str


class ReviewTextIn(BaseModel):
    text: str


class ReviewStatusIn(BaseModel):
    status: str


class SwitchIn(BaseModel):
    enabled: bool


@router.get("/api/page/review", summary="The shop's own review of Nuronixis")
def my_review(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    return ok(review_service.for_owner(db, page), "Review retrieved.")


@router.put("/api/page/review", summary="Write or change the shop's review (it waits for approval again)")
def save_my_review(data: ReviewIn, page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    return ok(review_service.save_own(db, page, data.stars, data.text), "Thank you! Your review is saved.")


@router.post("/api/page/review/photo", summary="Add or replace the review photo")
async def upload_review_photo(file: UploadFile = File(...), page: models.Page = Depends(auth.get_current_page),
                              db: Session = Depends(get_db)):
    raw = await file.read(review_service.PHOTO_MAX_BYTES + 1)
    return ok(review_service.set_own_photo(db, page, raw), "Photo saved.")


@router.delete("/api/page/review/photo", summary="Remove the review photo (the Page picture is shown instead)")
def remove_review_photo(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    return ok(review_service.remove_own_photo(db, page), "Photo removed.")


@router.get("/api/admin/site/reviews", summary="Every shop review and the home page switch")
def list_reviews(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(review_service.admin_list(db), "Reviews retrieved.")


@router.put("/api/admin/site/reviews/switch", summary="Show or hide the reviews section on the home page")
def switch_reviews(data: SwitchIn, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(review_service.set_enabled(db, data.enabled), "Saved.")


@router.get("/api/admin/site/reviews/{review_id}", summary="One shop review")
def get_review(review_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(review_service.get_admin(db, review_id), "Review retrieved.")


@router.put("/api/admin/site/reviews/{review_id}", summary="Fix spelling in a review's text")
def fix_review(review_id: uuid.UUID, data: ReviewTextIn, admin: models.Admin = Depends(_ADMIN),
               db: Session = Depends(get_db)):
    return ok(review_service.fix_spelling(db, review_id, data.text), "Review saved.")


@router.post("/api/admin/site/reviews/{review_id}/status", summary="Publish or hide a review")
def review_status(review_id: uuid.UUID, data: ReviewStatusIn, admin: models.Admin = Depends(_ADMIN),
                  db: Session = Depends(get_db)):
    return ok(review_service.set_status(db, review_id, data.status), "Review updated.")


@router.delete("/api/admin/site/reviews/{review_id}", summary="Delete a review")
def delete_review(review_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    review_service.delete(db, review_id)
    return ok(None, "Review deleted.")


# ── Welcome offer teaser ──────────────────────────────────────────────────────────────

class OfferIn(BaseModel):
    enabled: bool
    text_en: str
    text_bn: str


@router.get("/api/admin/site/offer", summary="The welcome offer line and its switch")
def get_offer(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(offer_service.settings_view(db), "Offer retrieved.")


@router.put("/api/admin/site/offer", summary="Save the welcome offer line (English and Bangla) and its switch")
def save_offer(data: OfferIn, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(offer_service.save(db, data.enabled, data.text_en, data.text_bn), "Offer saved.")


@router.get("/api/page/welcome-offer", summary="The welcome offer card for a new shop (null when not shown)")
def my_welcome_offer(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    return ok(offer_service.for_shop(db, page), "Offer retrieved.")


@router.get("/api/page/journey", summary="The shop's day with Nuronixis, out of 3 months")
def my_journey(page: models.Page = Depends(auth.get_current_page)):
    return ok(journey_service.for_shop(page), "Journey retrieved.")
