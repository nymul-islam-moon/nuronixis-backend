"""A page's Facebook profile photo, kept on our own storage (N61).

Meta's picture URL carries an expiry (`oe=...`), so it can't be stored and used
later. On connect we download the image once, validate it, re-encode it to a
small square JPEG and keep it under MEDIA_ROOT/page-photos/ (served publicly at
/media/page-photos/, see app.main). The file name is a content hash, which
doubles as a cache-buster when the photo changes.

Nothing here may break a connect or a page load: every public function
swallows its own failures and just leaves the page without a photo, so the
panel falls back to the page's first letter / the logo.
"""
from __future__ import annotations

import hashlib
import io
import logging
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy.orm import Session

from app import models
from app.core.settings import settings
from app.integrations import meta_graph
from app.modules.pages.repositories import page_repo

PUBLIC_PREFIX = "/media/page-photos"
STORED_SIDE = 256
MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024
DOWNLOAD_TIMEOUT_S = 8
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}
# Meta serves page photos from its CDN; refuse any other host.
_ALLOWED_HOST_SUFFIXES = (".fbcdn.net", ".facebook.com", ".fbsbx.com", ".akamaihd.net")
_DOWNLOAD_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NuronixisBot/1.0; +https://nuronixis.com)", "Accept": "image/*"}
RECHECK_MISSING = timedelta(hours=24)    # a page with no photo: look again after a day
RECHECK_PRESENT = timedelta(days=7)      # a page with a photo: refresh weekly


def photos_root() -> Path:
    return Path(settings.MEDIA_ROOT) / "page-photos"


def _dir() -> Path:
    path = photos_root()
    path.mkdir(parents=True, exist_ok=True)
    return path


def public_url(page: models.Page) -> str | None:
    """Relative URL of the stored photo, or None (also when the file is gone)."""
    name = getattr(page, "profile_picture", None)
    if name and (photos_root() / name).is_file():
        return f"{PUBLIC_PREFIX}/{name}"
    return None


# ── download + validate ────────────────────────────────────────────────────

class _PhotoRejected(Exception):
    pass


def _check_url(url: str) -> None:
    parts = urlparse(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not any(host.endswith(s) for s in _ALLOWED_HOST_SUFFIXES):
        raise _PhotoRejected("not a Meta CDN https URL")


def _fetch(url: str, client: httpx.Client | None = None) -> bytes:
    """Download at most MAX_DOWNLOAD_BYTES of an image. Raises _PhotoRejected."""
    _check_url(url)
    own = client is None
    client = client or httpx.Client(timeout=DOWNLOAD_TIMEOUT_S, follow_redirects=False, headers=_DOWNLOAD_HEADERS)
    try:
        with client.stream("GET", url) as resp:
            if resp.status_code != 200:
                raise _PhotoRejected(f"HTTP {resp.status_code}")
            if not (resp.headers.get("content-type") or "").lower().startswith("image/"):
                raise _PhotoRejected("not an image")
            if int(resp.headers.get("content-length") or 0) > MAX_DOWNLOAD_BYTES:
                raise _PhotoRejected("too large")
            data = bytearray()
            for chunk in resp.iter_bytes():
                data.extend(chunk)
                if len(data) > MAX_DOWNLOAD_BYTES:
                    raise _PhotoRejected("too large")
            return bytes(data)
    except httpx.HTTPError as exc:
        raise _PhotoRejected(f"download failed ({type(exc).__name__})")
    finally:
        if own:
            client.close()


def _normalize(raw: bytes) -> bytes:
    """Decode with Pillow (so only real images are kept), centre-crop to a square
    and re-encode as a small JPEG with no metadata."""
    try:
        with Image.open(io.BytesIO(raw)) as probe:
            probe.verify()
        img = Image.open(io.BytesIO(raw))
        img.load()
    except (UnidentifiedImageError, OSError, SyntaxError):
        raise _PhotoRejected("not a valid image")
    if img.format not in ALLOWED_FORMATS:
        raise _PhotoRejected("unsupported format")
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        flat = Image.new("RGB", img.size, (255, 255, 255))
        flat.paste(img.convert("RGBA"), mask=img.convert("RGBA").split()[-1])
        img = flat
    else:
        img = img.convert("RGB")
    img = ImageOps.fit(img, (STORED_SIDE, STORED_SIDE), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=85, optimize=True)
    return out.getvalue()


# ── storage ────────────────────────────────────────────────────────────────

def _write(jpeg: bytes) -> str:
    name = f"{hashlib.sha256(jpeg).hexdigest()[:16]}.jpg"
    target = _dir() / name
    if not target.is_file():
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(jpeg)
        tmp.replace(target)
    return name


def _delete_file(name: str | None, db: Session | None = None, keep_if_used: bool = True) -> None:
    """Remove a stored photo — unless another page still points at the same
    bytes (identical photos share one content-hash file)."""
    if not name:
        return
    if keep_if_used and db is not None and page_repo.profile_picture_in_use(db, name):
        return
    (photos_root() / name).unlink(missing_ok=True)


logger = logging.getLogger("app.page_photo")


def _log(page: models.Page, msg: str, level: int = logging.INFO) -> None:
    """Goes through `logging`, so it shows up in System Monitor -> Logs. Never
    put a photo URL or a token in `msg`: only hosts, status codes and reasons."""
    logger.log(level, "page=%s %s", page.id, msg)


def _usable(pic) -> bool:
    return isinstance(pic, dict) and bool(pic.get("url"))


def store_for_page(db: Session, page: models.Page, picture: dict | None,
                   lookup=None, retry_soon: bool = True) -> bool:
    """Save the photo described by Meta's `picture` data ({url, is_silhouette}).

    - `lookup`: optional callable returning the same shape, used once when the
      page list gave no photo (the dedicated /picture edge).
    - Meta's grey default avatar (is_silhouette) means "no photo": any stored
      one is dropped and the page counts as checked.
    - When we could not find out (no data, download refused) any stored photo is
      kept; `retry_soon` leaves a photo-less page unchecked so the next page
      profile load tries once more (the refresh itself passes False, so Meta is
      asked at most once per 24 h after that).
    Never raises. Returns True when a photo is stored afterwards."""
    now = datetime.utcnow()
    try:
        old = page.profile_picture
        unknown_at = now if (old or not retry_soon) else None
        pic = picture
        silhouette = isinstance(pic, dict) and bool(pic.get("is_silhouette"))
        if not _usable(pic) and not silhouette and lookup is not None:
            _log(page, "page list gave no photo, asking Meta's /picture edge")
            try:
                pic = lookup()
            except meta_graph.MetaGraphError as exc:
                _log(page, f"Meta /picture lookup failed: {exc}", logging.WARNING)
                pic = None
            silhouette = isinstance(pic, dict) and bool(pic.get("is_silhouette"))
        if silhouette:
            _log(page, "page has no profile photo (Meta default avatar)")
            page_repo.update_meta(db, page, {"profile_picture": None, "profile_picture_checked_at": now})
            _delete_file(old, db)
            return False
        if not _usable(pic):
            _log(page, "Meta returned no photo data", logging.WARNING)
            page_repo.update_meta(db, page, {"profile_picture_checked_at": unknown_at})
            return bool(old)
        try:
            name = _write(_normalize(_fetch(pic["url"])))
        except _PhotoRejected as exc:
            _log(page, f"photo not stored: {exc} (host={urlparse(pic['url']).hostname})", logging.WARNING)
            page_repo.update_meta(db, page, {"profile_picture_checked_at": unknown_at})
            return bool(old)
        page_repo.update_meta(db, page, {"profile_picture": name, "profile_picture_checked_at": now})
        if old and old != name:
            _delete_file(old, db)
        _log(page, f"photo stored ({name})")
        return True
    except Exception as exc:  # noqa: BLE001 — a photo must never break a connect or a page load
        db.rollback()
        _log(page, f"photo error ({type(exc).__name__})", logging.ERROR)
        return False


def remove_for_page(db: Session, page: models.Page) -> None:
    """Forget the photo (disconnect / delete). Never raises."""
    try:
        old = page.profile_picture
        if old or page.profile_picture_checked_at:
            page_repo.update_meta(db, page, {"profile_picture": None, "profile_picture_checked_at": None})
        _delete_file(old, db)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        _log(page, f"photo cleanup error ({type(exc).__name__})")


# ── lazy refresh for pages that were connected before this existed ─────────

def needs_refresh(page: models.Page, now: datetime | None = None) -> bool:
    if not (page.is_meta_connected and page.meta_page_id):
        return False
    now = now or datetime.utcnow()
    checked = page.profile_picture_checked_at
    if checked is None:
        return True
    wait = RECHECK_PRESENT if page.profile_picture else RECHECK_MISSING
    return now - checked >= wait


def refresh_in_background(page_id) -> None:
    """Look the photo up through Meta's public /picture edge. Own DB session, never
    raises — meant for FastAPI BackgroundTasks."""
    from app.core.database import SessionLocal
    db = SessionLocal()
    try:
        page = page_repo.get_by_id(db, page_id)
        if page is None or not needs_refresh(page):
            return
        try:
            picture = meta_graph.get_page_picture(page.meta_page_id)
        except meta_graph.MetaGraphError as exc:
            _log(page, f"Meta /picture lookup failed: {exc}", logging.WARNING)
            page_repo.update_meta(db, page, {"profile_picture_checked_at": datetime.utcnow()})
            return
        store_for_page(db, page, picture, retry_soon=False)
    except Exception as exc:  # noqa: BLE001
        logger.error("refresh error (%s)", type(exc).__name__)
    finally:
        db.close()
