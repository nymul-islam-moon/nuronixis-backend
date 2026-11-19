"""Search by what a product IS: the products' profiles (filled by the enrichment AI) answer kind, group,
meal, brand and exact-product questions in code, for any shop. Nothing here is written for one shop: the same
rules run on a mixed grocery, a tea-only shop, a cleaning-only shop and a one-brand shop.

DB tests run against the local test database (DATABASE_URL); skipped when there is none."""
import asyncio
import json
import uuid
from decimal import Decimal

import pytest

from app.modules.bot.services.ai import understand
from app.modules.catalog.repositories import product_profile_repo
from app.modules.catalog.services import catalog_taxonomy, product_profile
from app.modules.catalog.services.search import recipes

try:
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    with SessionLocal() as _db:
        _db.execute(models.Product.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False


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



# ---------- pure parts ----------

def test_profile_clean_requires_a_kind_and_normalizes():
    with pytest.raises(product_profile.ProfileError):
        product_profile.clean({"group": "food"})
    p = product_profile.clean({"kind": " Green Tea ", "food_state": "drink", "meals": ["breakfast", "brunch"],
                               "group": "Drinks", "brand": "Leafy", "search_terms": ["green cha", "green cha"]})
    assert p["kind"] == "green tea" and p["parent_kind"] == "green tea" and p["group"] == "drinks"
    assert p["meals"] == ["breakfast"] and p["search_terms"] == ["green cha"] and p["brand"] == "Leafy"
    assert product_profile.clean({"kind": "soap", "food_state": "x", "meals": ["lunch"]})["meals"] == []


def test_taxonomy_build_counts_and_orders():
    tax = catalog_taxonomy.build([("rice", "grain", "food", "A", "ingredient", 3, "চাল"),
                                  ("dal", "lentil", "food", None, "ingredient", 1, None),
                                  ("rice", "grain", "food", "B", "ingredient", 2, None)])
    assert [k["kind"] for k in tax["kinds"]] == ["rice", "dal"]
    assert tax["kinds"][0]["products"] == 5 and tax["kinds"][0]["kind_bn"] == "চাল"
    assert tax["groups"] == ["food"] and tax["brands"] == ["A", "B"] and tax["products"] == 6


def test_understanding_keeps_only_the_shops_own_words():
    tax = {"kinds": [{"kind": "rice"}, {"kind": "toilet cleaner"}], "groups": ["cleaning"], "brands": ["Harpic"]}
    raw = json.dumps({"type": "kind", "kinds": ["Rice", "pasta"], "group": "toys", "brand": "harpic",
                      "meal": "brunch", "max_price": "500", "sort": "cheap"})
    req = understand._clean(raw, tax)
    assert req["kinds"] == ["rice"] and req["group"] is None and req["brand"] == "Harpic"
    assert req["meal"] is None and req["max_price"] == 500.0 and req["sort"] is None
    assert understand._clean("not json", tax) is None
    assert understand._clean(json.dumps({"type": "dance"}), tax) is None


@pytest.mark.parametrize("asked,name,ok", [
    ("coca cola", "Coca-Cola 250ml", True), ("Coca-Cola", "Coca-Cola Zero (1L)", True),
    ("pepsi", "Coca-Cola 250ml", False), ("miniket rice 5kg", "Miniket Rice (5kg)", True), ("", "Rice", False),
])
def test_name_matches(asked, name, ok):
    assert recipes.name_matches(asked, name) is ok


# ---------- the answer rules on four kinds of shop ----------

def _p(kind, parent, group, state, meals=(), brand=None):
    return {"kind": kind, "kind_bn": "", "kind_banglish": "", "parent_kind": parent, "group": group, "brand": brand,
            "food_state": state, "meals": list(meals), "uses": [], "search_terms": []}


MIXED = [
    ("Miniket Rice", 80, _p("rice", "grain", "food", "ingredient", ["lunch", "dinner"])),
    ("Chinigura Rice", 140, _p("rice", "grain", "food", "ingredient", ["lunch"])),
    ("Basmati Rice", 220, _p("rice", "grain", "food", "ingredient", ["dinner"])),
    ("Mung Dal", 130, _p("dal", "lentil", "food", "ingredient", ["lunch"])),
    ("Chicken", 300, _p("chicken", "meat", "food", "needs_cooking", ["lunch", "dinner"])),
    ("Sandwich Bread", 70, _p("bread", "bakery", "food", "ready_to_eat", ["breakfast", "snack"])),
    ("Milk Bun", 30, _p("bun", "bakery", "food", "ready_to_eat", ["breakfast"])),
    ("Mixed Fruit Jelly", 150, _p("jelly", "spread", "food", "ready_to_eat", ["breakfast"])),
    ("Potato Chips", 20, _p("chips", "snack", "food", "ready_to_eat", ["snack"])),
    ("Coca-Cola 1L", 90, _p("soft drink", "drink", "drinks", "drink", ["lunch"], "Coca-Cola")),
    ("Pepsi 1L", 80, _p("soft drink", "drink", "drinks", "drink", ["lunch"], "Pepsi")),
    ("Mojo 1L", 70, _p("soft drink", "drink", "drinks", "drink", [], "Akij")),
    ("Toilet Cleaner Blue", 150, _p("toilet cleaner", "cleaner", "cleaning", "not_food", brand="Harpic")),
    ("Toilet Cleaner Lemon", 120, _p("toilet cleaner", "cleaner", "cleaning", "not_food", brand="Lizol")),
    ("Floor Cleaner", 180, _p("floor cleaner", "cleaner", "cleaning", "not_food", brand="Lizol")),
    ("Dish Wash Liquid", 95, _p("dish wash", "cleaner", "cleaning", "not_food", brand="Vim")),
    ("Laundry Detergent", 160, _p("detergent", "cleaner", "cleaning", "not_food", brand="Wheel")),
]
TEA = [
    ("Darjeeling Green Tea", 300, _p("green tea", "tea", "drinks", "drink", ["breakfast"])),
    ("Assam Black Tea", 250, _p("black tea", "tea", "drinks", "drink", ["breakfast"])),
    ("Chamomile Herbal Tea", 400, _p("herbal tea", "tea", "drinks", "drink", [])),
    ("Jasmine Green Tea", 350, _p("green tea", "tea", "drinks", "drink", [])),
]
CLEANING = [r for r in MIXED if r[2]["group"] == "cleaning"]
ONE_BRAND = [
    ("Acme Shampoo", 300, _p("shampoo", "hair care", "personal care", "not_food", brand="Acme")),
    ("Acme Conditioner", 320, _p("conditioner", "hair care", "personal care", "not_food", brand="Acme")),
    ("Acme Face Wash", 250, _p("face wash", "skin care", "personal care", "not_food", brand="Acme")),
]


@pytest.fixture
def shop():
    if not DB_OK:
        pytest.skip("needs the local test database")
    db = SessionLocal()
    made = []

    def make(rows):
        tag = uuid.uuid4().hex[:6]
        page = models.Page(page_username=f"rc{tag}", page_password_hash=auth.hash_password("pw12345678"))
        db.add(page)
        db.commit()
        made.append(page.id)
        for name, price, profile in rows:
            db.add(models.Product(page_id=page.id, product_name=name, base_name=name,
                                  group_key=f"{name.lower()}-{tag}", category="Shop", price=Decimal(price), stock=5,
                                  review_status="live", enriched_metadata={"profile": profile}))
        db.commit()
        return page.id

    yield db, make
    db.rollback()
    for pid in made:
        db.query(models.Product).filter_by(page_id=pid).delete()
        db.query(models.Page).filter_by(id=pid).delete()
    db.commit()
    db.close()


def _names(plan):
    return [p["product_name"] for p in plan.products]


def test_mixed_shop_requests(shop):
    db, make = shop
    pid = make(MIXED)
    ask = lambda req, cands=None: recipes.answer(db, pid, req, "q", cands)      # noqa: E731

    cleaning = _names(ask({"type": "group", "group": "cleaning"}))               # one per cleaning kind
    assert len(cleaning) == 4 and "Floor Cleaner" in cleaning and "Dish Wash Liquid" in cleaning
    assert set(_names(ask({"type": "kind", "kinds": ["rice"]}))) == {"Miniket Rice", "Chinigura Rice", "Basmati Rice"}
    assert set(_names(ask({"type": "kind", "kinds": ["toilet cleaner"]}))) == {"Toilet Cleaner Blue",
                                                                               "Toilet Cleaner Lemon"}
    eat = _names(ask({"type": "eat"}))                                           # ready to eat, no drinks
    assert set(eat) == {"Sandwich Bread", "Milk Bun", "Mixed Fruit Jelly", "Potato Chips"}
    breakfast = _names(ask({"type": "meal", "meal": "breakfast"}))               # never rice, dal or meat
    assert set(breakfast) == {"Sandwich Bread", "Milk Bun", "Mixed Fruit Jelly"}
    assert len(_names(ask({"type": "drink"}))) == 1                              # one per kind: soft drink
    cheap_rice = _names(ask({"type": "kind", "kinds": ["rice"], "max_price": 150, "sort": "price_asc"}))
    assert cheap_rice == ["Miniket Rice", "Chinigura Rice"]


def test_exact_product_with_cheaper_ones_and_missing_product(shop):
    db, make = shop
    pid = make(MIXED)
    coke = db.query(models.Product).filter_by(page_id=pid, product_name="Coca-Cola 1L").one()
    plan = recipes.answer(db, pid, {"type": "product", "product": "coca cola", "kinds": ["soft drink"]}, "coca cola",
                          [{"id": str(coke.id), "product_name": coke.product_name}])
    assert _names(plan) == ["Coca-Cola 1L", "Pepsi 1L", "Mojo 1L"] and plan.found and not plan.missing
    missing = recipes.answer(db, pid, {"type": "product", "product": "sprite", "kinds": ["soft drink"]}, "sprite", [])
    assert missing.missing == "sprite" and missing.found is None and len(missing.products) == 3


def test_tea_only_shop_parent_kind_gives_one_per_kind(shop):
    db, make = shop
    pid = make(TEA)
    tea = _names(recipes.answer(db, pid, {"type": "kind", "kinds": ["tea"]}, "tea"))
    assert len(tea) == 3                                         # green, black, herbal: one each
    green = _names(recipes.answer(db, pid, {"type": "kind", "kinds": ["green tea"]}, "green tea"))
    assert set(green) == {"Darjeeling Green Tea", "Jasmine Green Tea"}
    assert recipes.answer(db, pid, {"type": "eat"}, "food").products == []      # no food: the AI says so


def test_cleaning_only_and_one_brand_shops(shop):
    db, make = shop
    clean_pid, brand_pid = make(CLEANING), make(ONE_BRAND)
    assert len(recipes.answer(db, clean_pid, {"type": "group", "group": "cleaning"}, "q").products) == 4
    acme = _names(recipes.answer(db, brand_pid, {"type": "brand", "brand": "Acme"}, "acme"))
    assert set(acme) == {"Acme Shampoo", "Acme Conditioner", "Acme Face Wash"}
    hair = _names(recipes.answer(db, brand_pid, {"type": "kind", "kinds": ["hair care"]}, "hair"))
    assert set(hair) == {"Acme Shampoo", "Acme Conditioner"}
    tax = catalog_taxonomy.build(product_profile_repo.taxonomy_rows(db, brand_pid))
    assert tax["brands"] == ["Acme"] and tax["products"] == 3


def test_pages_never_see_each_others_products(shop):
    db, make = shop
    tea_pid, mixed_pid = make(TEA), make(MIXED)
    assert recipes.answer(db, tea_pid, {"type": "kind", "kinds": ["rice"]}, "rice").products == []
    assert all("Tea" not in n for n in _names(recipes.answer(db, mixed_pid, {"type": "drink"}, "drink")))
