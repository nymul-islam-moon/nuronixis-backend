"""Privacy Policy and Terms of Service, edited in Admin → Settings → Legal pages.

Each document is stored as sanitised HTML under `site.legal.<doc>` in
`global_config`, with its effective date and who last saved it. There is no
built-in copy: the admin pastes the documents in, and until then the public
page says it is not published yet. Every save goes through nh3 with a strict
allow-list: structure only (headings, paragraphs, lists, links,
emphasis, tables) — no styles, classes, scripts or event handlers.
"""
from __future__ import annotations

import json
from datetime import datetime

import nh3
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.modules.site.repositories import site_setting_repo

DOCS = {"privacy": "Privacy Policy", "terms": "Terms of Service"}
MAX_HTML_CHARS = 300_000

_TAGS = {
    "h1", "h2", "h3", "h4", "p", "br", "hr", "blockquote",
    "strong", "b", "em", "i", "u", "s", "code", "pre",
    "ul", "ol", "li", "a",
    "table", "thead", "tbody", "tr", "th", "td",
}
_ATTRIBUTES = {"a": {"href", "title"}, "th": {"colspan", "rowspan"}, "td": {"colspan", "rowspan"}}
_URL_SCHEMES = {"http", "https", "mailto", "tel"}


def _key(doc: str) -> str:
    return f"site.legal.{doc}"


def _check_doc(doc: str) -> None:
    if doc not in DOCS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown legal page.")


def sanitize(html: str) -> str:
    return nh3.clean(html, tags=_TAGS, attributes=_ATTRIBUTES, url_schemes=_URL_SCHEMES,
                     link_rel="noopener noreferrer nofollow").strip()


def _plain_text(html: str) -> str:
    return nh3.clean(html, tags=set()).strip()


def _today() -> str:
    now = datetime.utcnow()
    return f"{now.strftime('%B')} {now.day}, {now.year}"


def get_document(db: Session, doc: str) -> dict | None:
    _check_doc(doc)
    raw = site_setting_repo.get_value(db, _key(doc))
    if not raw:
        return None
    data = json.loads(raw)
    return {"doc": doc, "title": DOCS[doc], **data}


def save_document(db: Session, doc: str, html: str, updated_by: str) -> dict:
    _check_doc(doc)
    if len(html) > MAX_HTML_CHARS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The document is too long.")
    clean = sanitize(html)
    if len(_plain_text(clean)) < 50:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"The {DOCS[doc]} can't be empty.")
    data = {
        "html": clean,
        "effective_date": _today(),
        "updated_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "updated_by": updated_by,
    }
    site_setting_repo.set_value(db, _key(doc), json.dumps(data), f"{DOCS[doc]} (HTML)")
    return {"doc": doc, "title": DOCS[doc], **data}

