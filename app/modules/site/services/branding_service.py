"""Website branding: the logo the admin uploads in Settings.

Files live under MEDIA_ROOT/site/branding/ and are served publicly at
/media/site/... (see app.main). Every upload is decoded and re-encoded as PNG
with Pillow, so only real images are ever stored (no SVG/HTML/polyglots) and
metadata is stripped. The file name is a content hash, which doubles as a
cache-buster when the logo changes.
"""
from __future__ import annotations

import hashlib
import io
from pathlib import Path

from fastapi import HTTPException, status
from PIL import Image, UnidentifiedImageError
from sqlalchemy.orm import Session

from app.core.settings import settings
from app.modules.site.repositories import site_setting_repo

LOGO_KEY = "site.logo_file"
PUBLIC_PREFIX = "/media/site"
BRANDING_DIR = "branding"

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
ALLOWED_FORMATS = {"PNG", "JPEG", "WEBP"}
MIN_SIDE = 128
MAX_STORED_SIDE = 1024


def site_media_root() -> Path:
    return Path(settings.MEDIA_ROOT) / "site"


def _branding_dir() -> Path:
    path = site_media_root() / BRANDING_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def get_branding(db: Session) -> dict:
    name = site_setting_repo.get_value(db, LOGO_KEY)
    if name and (_branding_dir() / name).is_file():
        return {"logo_url": f"{PUBLIC_PREFIX}/{BRANDING_DIR}/{name}"}
    return {"logo_url": None}


def _normalize(raw: bytes) -> bytes:
    """Validate the upload and return it re-encoded as PNG (max 1024px side)."""
    if len(raw) > MAX_UPLOAD_BYTES:
        raise _bad_request("Logo is too large. Maximum size is 5 MB.")
    try:
        with Image.open(io.BytesIO(raw)) as probe:
            probe.verify()
        img = Image.open(io.BytesIO(raw))
        img.load()
    except (UnidentifiedImageError, OSError, SyntaxError):
        raise _bad_request("That file is not a valid image. Upload a PNG, JPG or WebP.")
    if img.format not in ALLOWED_FORMATS:
        raise _bad_request("Unsupported format. Upload a PNG, JPG or WebP.")
    if min(img.size) < MIN_SIDE:
        raise _bad_request(f"Logo is too small. Use at least {MIN_SIDE}×{MIN_SIDE} px (1024×1024 recommended).")

    img = img.convert("RGBA")
    img.thumbnail((MAX_STORED_SIDE, MAX_STORED_SIDE), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def _clear_branding_dir(keep: str | None = None) -> None:
    for f in _branding_dir().glob("logo-*.png"):
        if f.name != keep:
            f.unlink(missing_ok=True)


def save_logo(db: Session, raw: bytes) -> dict:
    png = _normalize(raw)
    name = f"logo-{hashlib.sha256(png).hexdigest()[:16]}.png"
    target = _branding_dir() / name
    tmp = target.with_suffix(".tmp")
    tmp.write_bytes(png)
    tmp.replace(target)
    site_setting_repo.set_value(db, LOGO_KEY, name, "Website logo file in media/site/branding/")
    _clear_branding_dir(keep=name)
    return get_branding(db)


def remove_logo(db: Session) -> dict:
    site_setting_repo.delete_value(db, LOGO_KEY)
    _clear_branding_dir()
    return get_branding(db)
