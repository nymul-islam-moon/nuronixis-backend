"""The business behind the product (Nuronixis, trade licence of Dhaka North City Corporation) and how to reach it.

Shown on the public website (footer, contact section, legal pages, Data Deletion
page) and used by the built-in Privacy Policy and Terms. The admin fills it in
under Settings → Company details, so nothing needs a release when the address,
phone or email are known. Stored as plain text under `site.company.*` in
`global_config`; empty values are simply not shown.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.modules.site.repositories import site_setting_repo

PRODUCT_NAME = "Nuronixis"
FIELDS = ("name", "owner", "website", "address", "phone", "email", "support_url")
DEFAULTS = {
    "name": "Nuronixis",
    "owner": "Nymul Islam Moon",
    "website": "https://nuronixis.com",
    "address": "H12, Road 1, Pallabi, Mirpur 12, Dhaka-1216, Bangladesh",
    "phone": "",
    "email": "",
    "support_url": "https://www.facebook.com/profile.php?id=61595458403534",
}
_LABELS = {
    "name": "Company name", "owner": "Proprietor", "website": "Company website", "address": "Company address",
    "phone": "Company phone", "email": "Company email", "support_url": "Support link",
}


def _key(field: str) -> str:
    return f"site.company.{field}"


def get_company(db: Session) -> dict:
    """The company details with defaults filled in, plus the product name."""
    out = {"product_name": PRODUCT_NAME}
    for field in FIELDS:
        stored = site_setting_repo.get_value(db, _key(field))
        out[field] = DEFAULTS[field] if stored is None else stored
    return out


def save_company(db: Session, values: dict) -> dict:
    """Store the (already validated) values. An empty value clears the field; the
    company name falls back to its default when cleared."""
    for field in FIELDS:
        if field not in values:
            continue
        value = (values[field] or "").strip()
        if field == "name" and not value:           # the name is never blank: back to the default
            site_setting_repo.delete_value(db, _key(field))
            continue
        site_setting_repo.set_value(db, _key(field), value, _LABELS[field])
    return get_company(db)
