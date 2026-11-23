"""The welcome offer teaser: a short line telling new shops they get free messages.

Only the words live here (English and Bangla) with an on/off switch; the real free messages are given by the super
admin with the existing top-up tool. The home page shows the line as a banner; a shop sees it as a card on its
dashboard during its first NEW_SHOP_DAYS days.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app import models
from app.core.http_errors import bad_request
from app.modules.site.repositories import site_setting_repo

KEYS = {"enabled": "site.offer_enabled", "text_en": "site.offer_text_en", "text_bn": "site.offer_text_bn"}
TEXT_MAX = 160
NEW_SHOP_DAYS = 14
DEFAULT_EN = "New shops get free messages to start. Join now and see for yourself."
DEFAULT_BN = "নতুন শপগুলো শুরুতে পাচ্ছে ফ্রি মেসেজ। এখনই যোগ দিন, নিজেই দেখুন।"


def settings_view(db: Session) -> dict:
    return {
        "enabled": site_setting_repo.get_value(db, KEYS["enabled"]) == "1",
        "text_en": site_setting_repo.get_value(db, KEYS["text_en"]) or DEFAULT_EN,
        "text_bn": site_setting_repo.get_value(db, KEYS["text_bn"]) or DEFAULT_BN,
        "text_max": TEXT_MAX,
        "new_shop_days": NEW_SHOP_DAYS,
    }


def save(db: Session, enabled: bool, text_en: str, text_bn: str) -> dict:
    en, bn = " ".join((text_en or "").split()), " ".join((text_bn or "").split())
    if not en or not bn:
        raise bad_request("Write the offer line in both English and Bangla.")
    if len(en) > TEXT_MAX or len(bn) > TEXT_MAX:
        raise bad_request(f"Keep it short: at most {TEXT_MAX} characters.")
    site_setting_repo.set_value(db, KEYS["text_en"], en, "Welcome offer line (English).")
    site_setting_repo.set_value(db, KEYS["text_bn"], bn, "Welcome offer line (Bangla).")
    site_setting_repo.set_value(db, KEYS["enabled"], "1" if enabled else "0", "Show the welcome offer line.")
    return settings_view(db)


def public(db: Session) -> dict | None:
    """The home page banner, or None when switched off."""
    s = settings_view(db)
    return {"text_en": s["text_en"], "text_bn": s["text_bn"]} if s["enabled"] else None


def for_shop(db: Session, page: models.Page) -> dict | None:
    """The dashboard card: only while switched on and during the shop's first NEW_SHOP_DAYS days."""
    offer = public(db)
    if offer is None or page.created_at is None:
        return None
    left = (page.created_at + timedelta(days=NEW_SHOP_DAYS) - datetime.utcnow()).days + 1
    if left <= 0:
        return None
    return {**offer, "days_left": min(left, NEW_SHOP_DAYS)}
