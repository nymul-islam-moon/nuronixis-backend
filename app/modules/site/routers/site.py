"""Website branding endpoints: a public read for every page of the site and
admin-only logo upload/removal (Admin → Settings → Branding)."""
from fastapi import APIRouter, Depends, File, UploadFile
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.modules.site.services import branding_service

router = APIRouter(tags=["site"])
_ADMIN = auth.get_current_admin


@router.get("/api/site/branding", summary="Public website branding (logo URL)")
def get_branding(db: Session = Depends(get_db)):
    return ok(branding_service.get_branding(db), "Branding retrieved.")


@router.post("/api/admin/site/branding/logo", summary="Upload the website logo")
async def upload_logo(file: UploadFile = File(...),
                      admin: models.Admin = Depends(_ADMIN),
                      db: Session = Depends(get_db)):
    raw = await file.read(branding_service.MAX_UPLOAD_BYTES + 1)
    return ok(branding_service.save_logo(db, raw), "Logo updated.")


@router.delete("/api/admin/site/branding/logo", summary="Remove the website logo")
def delete_logo(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(branding_service.remove_logo(db), "Logo removed.")
