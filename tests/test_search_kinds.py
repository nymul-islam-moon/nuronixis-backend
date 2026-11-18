"""A customer who asks for a kind of product sees every product of that kind.

The live bug: "What kind of rice do you have?" showed only Chinigura (the word "kind" matched its description,
so the search returned one clear winner), and "rice" showed only Rice Bran Oil. Runs against the local test
database (DATABASE_URL); skipped when there is none."""
import asyncio
import uuid
from decimal import Decimal

import pytest

from app.modules.bot.services.ai import engine

try:
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    with SessionLocal() as _db:
        _db.execute(models.Product.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False


@pytest.mark.parametrize("text,kind", [
    ("rice", "rice"), ("What kind of rice do you have?", "rice"), ("chal ache?", "rice"), ("চাল আছে?", "rice"),
    ("Do you have other varieties of dal", "dal"), ("tel", "oil"),
    ("Chinigura rice e ki ki size ache?", None), ("Miniket rice 1kg 2", None), ("hi", "hi"),
])
def test_kind_word(text, kind):
    assert engine._kind_word(text) == kind


def test_kind_guard_shows_every_product_of_the_kind():
    pool = [{"id": 1, "product_name": "Chinigura Aromatic Rice (1kg)"}, {"id": 2, "product_name": "Miniket Rice (5kg)"},
            {"id": 3, "product_name": "Rice Bran Oil (1L)"}, {"id": 4, "product_name": "Basmati Rice (1kg)"}]

    class D:
        action, products, sort, say = "show_products", ["3"], None, "জি"
    d = D()
    engine._apply_kind_guard("rice", d, pool)
    assert d.products == ["1", "2", "4"]                       # rice bran oil is oil
    d2 = D()
    d2.action, d2.say = "ask_clarify", "কোনটা?"
    engine._apply_kind_guard("what kind of rice do you have", d2, pool)
    assert d2.action == "show_products" and d2.say == "" and len(d2.products) == 3
    d3 = D()
    d3.sort = "price_asc"
    engine._apply_kind_guard("rice", d3, pool)
    assert d3.products == ["3"]                                # a sorted answer is left to the sort


@pytest.mark.skipif(not DB_OK, reason="needs the local test database")
def test_wide_search_returns_every_rice_not_one_winner():
    from app.modules.catalog.services.search import cascade
    db = SessionLocal()
    tag = uuid.uuid4().hex[:6]
    page = models.Page(page_username=f"sk{tag}", page_password_hash=auth.hash_password("pw12345678"))
    db.add(page)
    db.commit()
    names = [("Chinigura Aromatic Rice", "aromatic kind of rice for polao"), ("Miniket Rice", "daily rice"),
             ("Basmati Rice", "long grain rice"), ("Najirshail Rice", "fine rice")]
    for n, sem in names:
        db.add(models.Product(page_id=page.id, product_name=n, base_name=n, group_key=f"{n.lower()}-{tag}",
                              category="Grocery", price=Decimal("100"), stock=5, review_status="live",
                              semantic_text=sem))
    db.commit()
    try:
        q = "what kind of rice do you have?"
        wide = asyncio.run(cascade.search_products(db, page.id, q, limit=8, wide=True))
        assert {r["product_name"] for r in wide["results"]} == {n for n, _ in names}
    finally:
        db.rollback()
        db.query(models.Product).filter_by(page_id=page.id).delete()
        db.query(models.Page).filter_by(id=page.id).delete()
        db.commit()
        db.close()


@pytest.mark.parametrize("text,has", [
    ("something for breakfast", "eggs"), ("nasta te ki ache?", "eggs"), ("সকালের নাস্তা", "eggs"),
    ("do you have anything to eat?", "rice"), ("kichu khabar ache?", "rice"), ("snacks", "chips"),
    ("rice", None), ("hi", None), ("Miniket rice 1kg 2", None),
])
def test_meals_are_searched_by_typical_products(text, has):
    q = engine._meal_query(text)
    assert (q is None) if has is None else (has in q)


def test_one_product_per_kind():
    pool = [{"id": 1, "product_name": "Farm Eggs (6 pcs)"}, {"id": 2, "product_name": "Farm Eggs (12 pcs)"},
            {"id": 3, "product_name": "Frozen Paratha (10 pcs)"}, {"id": 4, "product_name": "Black Tea (200g)"}]
    assert engine._one_per_kind(pool) == ["1", "3", "4"]
