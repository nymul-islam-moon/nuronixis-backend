"""Shop reviews of Nuronixis for the home page.

A shop owner writes one review (stars, text, an optional photo). It stays off the home page until the super
admin publishes it; when the owner changes it, it waits again. The super admin may only fix spelling in the text
(stars and photo stay the owner's). The home page shows reviews only while the global switch is on and at least
MIN_TO_SHOW are published, so a lone review never looks like an empty shop window.
"""
from __future__ import annotations

import difflib
import hashlib
import io
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy.orm import Session

from app import models
from app.core.http_errors import bad_request
from app.core.settings import settings
from app.modules.pages.services import page_service
from app.modules.site.services import journey_service
from app.modules.site.repositories import review_repo, site_setting_repo

SWITCH_KEY = "site.reviews_enabled"
MIN_TO_SHOW = 3
TEXT_MIN, TEXT_MAX = 20, 600
STATUSES = ("waiting", "published", "hidden")
PHOTO_MAX_BYTES = 5 * 1024 * 1024
PHOTO_SIDE = 320
PHOTO_FORMATS = {"JPEG", "PNG", "WEBP"}
PUBLIC_PREFIX = "/media/site/reviews"
SPELLING_ONLY_RATIO = 0.8          # an admin edit must keep the text at least this similar
ELIGIBLE_AFTER = timedelta(days=14)  # a shop reviews Nuronixis once it has been on it this long


def _photos_dir() -> Path:
    path = Path(settings.MEDIA_ROOT) / "site" / "reviews"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _photo_url(name: str | None) -> str | None:
    if name and (_photos_dir() / name).is_file():
        return f"{PUBLIC_PREFIX}/{name}"
    return None


def _not_found():
    return bad_request("This review no longer exists.", 404)


# ── the global switch ─────────────────────────────────────────────────────

def is_enabled(db: Session) -> bool:
    return site_setting_repo.get_value(db, SWITCH_KEY) == "1"


def set_enabled(db: Session, enabled: bool) -> dict:
    site_setting_repo.set_value(db, SWITCH_KEY, "1" if enabled else "0", "Show shop reviews on the home page.")
    return admin_list(db)


# ── views ─────────────────────────────────────────────────────────────────

def _shop_name(row: models.ShopReview) -> str:
    return (row.page.page_name if row.page else None) or "A Nuronixis shop"


def _serialize(row: models.ShopReview) -> dict:
    return {
        "id": str(row.id), "stars": row.stars, "text": row.text, "status": row.status,
        "edited_by_admin": row.edited_by_admin,
        "photo_url": _photo_url(row.photo),
        "page_picture": page_service.profile_picture_url(row.page) if row.page else None,
        "shop_name": _shop_name(row),
        "created_at": row.created_at.isoformat() + "Z" if row.created_at else None,
        "updated_at": row.updated_at.isoformat() + "Z" if row.updated_at else None,
    }


def public_list(db: Session) -> list[dict]:
    """What the home page shows: nothing unless switched on and at least MIN_TO_SHOW are published."""
    if not is_enabled(db):
        return []
    rows = review_repo.list_published(db)
    if len(rows) < MIN_TO_SHOW:
        return []
    out = []
    for r in rows:
        s = _serialize(r)
        out.append({"id": s["id"], "stars": s["stars"], "text": s["text"], "shop_name": s["shop_name"],
                    "photo_url": s["photo_url"] or s["page_picture"]})
    return out


def admin_list(db: Session) -> dict:
    items = [_serialize(r) for r in review_repo.list_all(db)]
    published = sum(1 for i in items if i["status"] == "published")
    return {"enabled": is_enabled(db), "min_to_show": MIN_TO_SHOW, "published": published,
            "shown_on_home": is_enabled(db) and published >= MIN_TO_SHOW, "items": items}


def get_admin(db: Session, review_id: uuid.UUID) -> dict:
    row = review_repo.get(db, review_id)
    if row is None:
        raise _not_found()
    return _serialize(row)


def eligible_at(page: models.Page) -> datetime | None:
    """When the shop may first review: 14 days after its Page connected to Meta. None while it is not connected."""
    since = journey_service.connected_since(page)
    return since + ELIGIBLE_AFTER if since else None


def is_eligible(page: models.Page) -> bool:
    at = eligible_at(page)
    return at is not None and datetime.utcnow() >= at


def for_owner(db: Session, page: models.Page) -> dict:
    row = review_repo.for_page(db, page.id)
    at = eligible_at(page)
    return {"review": _serialize(row) if row else None,
            "eligible": is_eligible(page),
            "eligible_at": at.isoformat() + "Z" if at else None,
            "page_picture": page_service.profile_picture_url(page),
            "limits": {"text_min": TEXT_MIN, "text_max": TEXT_MAX, "photo_max_mb": PHOTO_MAX_BYTES // (1024 * 1024)}}


def _require_eligible_or_reviewed(db: Session, page: models.Page) -> None:
    """A shop that has not reviewed yet waits until it is eligible; an existing review can always be changed."""
    if review_repo.for_page(db, page.id) is None and not is_eligible(page):
        raise bad_request("You can review Nuronixis after 14 days with us. Thank you for your patience!", 403)


# ── the shop owner ────────────────────────────────────────────────────────

def _clean_text(text: str | None) -> str:
    value = " ".join((text or "").split())
    if len(value) < TEXT_MIN:
        raise bad_request(f"Write a little more: at least {TEXT_MIN} characters.")
    if len(value) > TEXT_MAX:
        raise bad_request(f"Keep it shorter: at most {TEXT_MAX} characters.")
    return value


def save_own(db: Session, page: models.Page, stars: int, text: str) -> dict:
    """Write or change the Page's review; every change waits for the super admin again."""
    if stars not in range(1, 6):
        raise bad_request("Choose from 1 to 5 stars.")
    _require_eligible_or_reviewed(db, page)
    value = _clean_text(text)
    row = review_repo.for_page(db, page.id)
    if row is None:
        review_repo.add(db, models.ShopReview(page_id=page.id, stars=stars, text=value, status="waiting"))
    elif row.stars != stars or row.text != value:
        row.stars, row.text, row.status = stars, value, "waiting"
        row.edited_by_admin, row.published_at = False, None
    db.commit()
    return for_owner(db, page)


def _normalize_photo(raw: bytes) -> bytes:
    """Only real images pass: decode, turn upright, crop to a square and re-encode a small JPEG without metadata."""
    try:
        with Image.open(io.BytesIO(raw)) as probe:
            probe.verify()
        img = Image.open(io.BytesIO(raw))
        img.load()
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
        raise bad_request("This file is not a photo we can use. Upload a JPG, PNG or WEBP image.")
    if img.format not in PHOTO_FORMATS:
        raise bad_request("Upload a JPG, PNG or WEBP image.")
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        rgba = img.convert("RGBA")
        flat = Image.new("RGB", img.size, (255, 255, 255))
        flat.paste(rgba, mask=rgba.split()[-1])
        img = flat
    else:
        img = img.convert("RGB")
    img = ImageOps.fit(img, (PHOTO_SIDE, PHOTO_SIDE), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=85, optimize=True)
    return out.getvalue()


def _drop_photo_file(db: Session, name: str | None) -> None:
    if name and not review_repo.photo_in_use(db, name):
        (_photos_dir() / name).unlink(missing_ok=True)


def set_own_photo(db: Session, page: models.Page, raw: bytes) -> dict:
    _require_eligible_or_reviewed(db, page)
    row = review_repo.for_page(db, page.id)
    if row is None:
        raise bad_request("Save your review first, then add a photo.")
    if len(raw) > PHOTO_MAX_BYTES:
        raise bad_request(f"The photo is too large: at most {PHOTO_MAX_BYTES // (1024 * 1024)} MB.")
    jpeg = _normalize_photo(raw)
    name = f"{hashlib.sha256(jpeg).hexdigest()[:20]}.jpg"
    target = _photos_dir() / name
    if not target.is_file():
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(jpeg)
        tmp.replace(target)
    old = row.photo
    if old != name:
        row.photo, row.status, row.published_at = name, "waiting", None
        db.commit()
        _drop_photo_file(db, old)
    return for_owner(db, page)


def remove_own_photo(db: Session, page: models.Page) -> dict:
    row = review_repo.for_page(db, page.id)
    if row is not None and row.photo:
        old, row.photo = row.photo, None
        db.commit()
        _drop_photo_file(db, old)
    return for_owner(db, page)


# ── the super admin ───────────────────────────────────────────────────────

def fix_spelling(db: Session, review_id: uuid.UUID, text: str) -> dict:
    """Only small corrections: the meaning stays the owner's."""
    row = review_repo.get(db, review_id)
    if row is None:
        raise _not_found()
    value = _clean_text(text)
    if value != row.text:
        if difflib.SequenceMatcher(None, row.text, value).ratio() < SPELLING_ONLY_RATIO:
            raise bad_request("Only small spelling fixes are allowed. The words are the shop owner's.")
        row.text, row.edited_by_admin = value, True
        db.commit()
    return _serialize(row)


def set_status(db: Session, review_id: uuid.UUID, status: str) -> dict:
    if status not in ("published", "hidden"):
        raise bad_request("Choose published or hidden.")
    row = review_repo.get(db, review_id)
    if row is None:
        raise _not_found()
    row.status = status
    row.published_at = datetime.utcnow() if status == "published" else None
    db.commit()
    return _serialize(row)


def delete(db: Session, review_id: uuid.UUID) -> None:
    row = review_repo.get(db, review_id)
    if row is None:
        raise _not_found()
    photo = row.photo
    review_repo.delete(db, row)
    db.commit()
    _drop_photo_file(db, photo)
