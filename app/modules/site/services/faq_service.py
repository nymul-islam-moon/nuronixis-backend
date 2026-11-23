"""The home page FAQ: the super admin adds, edits, deletes and orders the questions (English and Bangla).

The first questions are written once on the first start; after that only the super admin changes them (deleting
them all does not bring them back). Answers speak about outcomes, never about how the system works inside.
"""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app import models
from app.core.http_errors import bad_request
from app.modules.site.repositories import faq_repo, site_setting_repo

SEEDED_KEY = "site.faq_seeded"
LIMITS = {"question_en": 200, "question_bn": 200, "answer_en": 1500, "answer_bn": 1500}

DEFAULT_FAQS = [
    ("Do I need a website?",
     "No. Everything happens on your Facebook Page's Messenger, where your customers already talk to you.",
     "আমার কি ওয়েবসাইট লাগবে?",
     "না। সবকিছু হয় আপনার ফেসবুক পেজের মেসেঞ্জারে, যেখানে আপনার কাস্টমাররা আগে থেকেই আপনার সাথে কথা বলে।"),
    ("Which languages does Nuronixis AI understand?",
     "Bangla, English and Banglish (Bangla written in English letters), the way your customers really write.",
     "Nuronixis AI কোন কোন ভাষা বোঝে?",
     "বাংলা, ইংরেজি আর বাংলিশ (ইংরেজি অক্ষরে লেখা বাংলা) — কাস্টমাররা আসলে যেভাবে লেখে।"),
    ("Who confirms the orders?",
     "You do. Every order waits in your dashboard until you check and confirm it. Nothing is final without you.",
     "অর্ডার কে নিশ্চিত করে?",
     "আপনি। প্রতিটি অর্ডার আপনার ড্যাশবোর্ডে অপেক্ষা করে, যতক্ষণ না আপনি যাচাই করে নিশ্চিত করেন। আপনাকে ছাড়া কিছুই চূড়ান্ত হয় না।"),
    ("Can I still reply to customers myself?",
     "Yes. You can answer any customer yourself, any time, from your panel.",
     "আমি কি নিজেও কাস্টমারকে উত্তর দিতে পারব?",
     "হ্যাঁ। আপনার প্যানেল থেকে যেকোনো সময় যেকোনো কাস্টমারকে নিজেই উত্তর দিতে পারবেন।"),
    ("How long does it take to start?",
     "Usually less than half an hour: connect your Facebook Page, add your products, and you are ready.",
     "শুরু করতে কত সময় লাগে?",
     "সাধারণত আধা ঘণ্টারও কম: ফেসবুক পেজ যুক্ত করুন, পণ্য যোগ করুন, ব্যস প্রস্তুত।"),
    ("Do I need any technical knowledge?",
     "No. If you can use Facebook, you can use Nuronixis AI.",
     "আমার কি কোনো টেকনিক্যাল জ্ঞান লাগবে?",
     "না। আপনি ফেসবুক চালাতে পারলে Nuronixis AI-ও চালাতে পারবেন।"),
    ("How can my customers pay?",
     "The way you choose: bKash, Nagad, cash on delivery and more. You set your payment methods yourself.",
     "আমার কাস্টমাররা কীভাবে পেমেন্ট করবে?",
     "আপনি যেভাবে চান: বিকাশ, নগদ, ক্যাশ অন ডেলিভারি সহ আরও। পেমেন্টের উপায় আপনি নিজেই ঠিক করবেন।"),
    ("Is my customers' data safe?",
     "Yes. Customer chats are kept only as long as needed and then deleted, and we never sell any data.",
     "আমার কাস্টমারদের তথ্য কি নিরাপদ?",
     "হ্যাঁ। কাস্টমারের চ্যাট শুধু যতদিন দরকার ততদিন রাখা হয়, তারপর মুছে ফেলা হয়। আমরা কোনো তথ্য বিক্রি করি না।"),
    ("What happens when my plan's messages run out?",
     "Nuronixis AI pauses until you renew or top up. Your Page keeps working as usual and you can reply yourself.",
     "আমার প্ল্যানের মেসেজ শেষ হয়ে গেলে কী হবে?",
     "রিনিউ বা টপ-আপ না করা পর্যন্ত Nuronixis AI বিরতিতে থাকে। আপনার পেজ আগের মতোই চলে, আর আপনি নিজে উত্তর দিতে পারেন।"),
    ("Can I sell products with sizes or colours?",
     "Yes. A product can have options like sizes, weights or colours, each with its own price and stock.",
     "সাইজ বা রঙসহ পণ্য কি বিক্রি করা যাবে?",
     "হ্যাঁ। একটি পণ্যের সাইজ, ওজন বা রঙের মতো অপশন থাকতে পারে, প্রতিটির আলাদা দাম আর স্টক সহ।"),
]


def seed_once(db: Session) -> None:
    """Write the first questions on the first start only (never again, even when the admin deletes them all)."""
    if site_setting_repo.get_value(db, SEEDED_KEY):
        return
    if faq_repo.count(db) == 0:
        for i, (qe, ae, qb, ab) in enumerate(DEFAULT_FAQS):
            faq_repo.add(db, models.FaqItem(position=i, question_en=qe, answer_en=ae, question_bn=qb, answer_bn=ab))
    site_setting_repo.set_value(db, SEEDED_KEY, "1", "The home page FAQ was filled with its first questions.")


def serialize(row: models.FaqItem) -> dict:
    return {"id": str(row.id), "position": row.position, "is_active": row.is_active,
            "question_en": row.question_en, "answer_en": row.answer_en,
            "question_bn": row.question_bn, "answer_bn": row.answer_bn,
            "updated_at": row.updated_at.isoformat() + "Z" if row.updated_at else None}


def public_list(db: Session) -> list[dict]:
    return [{k: v for k, v in serialize(r).items() if k not in ("is_active", "updated_at")} for r in faq_repo.list_active(db)]


def admin_list(db: Session) -> list[dict]:
    return [serialize(r) for r in faq_repo.list_all(db)]


def _clean(data: dict, partial: bool) -> dict:
    out = {}
    for field, limit in LIMITS.items():
        if field not in data or data[field] is None:
            if not partial:
                raise bad_request("Write the question and the answer in both English and Bangla.")
            continue
        value = str(data[field]).strip()
        if not value:
            raise bad_request("Write the question and the answer in both English and Bangla.")
        if len(value) > limit:
            raise bad_request(f"Keep it shorter: at most {limit} characters.")
        out[field] = value
    if "is_active" in data and data["is_active"] is not None:
        out["is_active"] = bool(data["is_active"])
    return out


def create(db: Session, data: dict) -> dict:
    row = faq_repo.add(db, models.FaqItem(position=faq_repo.next_position(db), **_clean(data, partial=False)))
    db.commit()
    return serialize(row)


def update(db: Session, faq_id: uuid.UUID, data: dict) -> dict:
    row = faq_repo.get(db, faq_id)
    if row is None:
        raise bad_request("This question no longer exists.", 404)
    for k, v in _clean(data, partial=True).items():
        setattr(row, k, v)
    db.commit()
    return serialize(row)


def delete(db: Session, faq_id: uuid.UUID) -> None:
    row = faq_repo.get(db, faq_id)
    if row is None:
        raise bad_request("This question no longer exists.", 404)
    faq_repo.delete(db, row)
    db.commit()


def reorder(db: Session, ids: list[uuid.UUID]) -> list[dict]:
    """The new order of all questions (ids not listed keep their place after the listed ones)."""
    rows = {r.id: r for r in faq_repo.list_all(db)}
    if not set(ids) <= set(rows):
        raise bad_request("A question in the new order no longer exists.")
    order = list(ids) + [i for i in rows if i not in ids]
    for pos, i in enumerate(order):
        rows[i].position = pos
    db.commit()
    return admin_list(db)
