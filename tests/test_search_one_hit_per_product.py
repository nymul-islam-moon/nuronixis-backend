"""Search keeps the best hit of each product, so a product's variants never crowd out other products."""
import asyncio
import uuid
from types import SimpleNamespace

import pytest

from app.modules.catalog.services.search import cascade


def _row(name, group=None, score=0.9):
    p = SimpleNamespace(id=uuid.uuid4(), product_name=name, group_key=group, category="c", price=10,
                        discount_price=None, stock=1, post_link=None)
    return p, score


def test_variants_of_one_product_take_one_place_and_other_products_keep_theirs():
    scored = [_row("Polo (red)", "polo"), _row("Polo (blue)", "polo"), _row("Polo (green)", "polo"),
              _row("Pant (black)", "pant", 0.89), _row("Cap", None, 0.88)]
    out = cascade._resolve_tier(scored, "keyword_contains", "found", limit=5)
    assert out["tier"] == "choose"
    assert [r["product_name"] for r in out["results"]] == ["Polo (red)", "Pant (black)", "Cap"]


def test_variants_of_a_single_product_are_a_clear_match_not_a_choice():
    scored = [_row("Rice (1kg)", "rice"), _row("Rice (2kg)", "rice"), _row("Rice (5kg)", "rice")]
    out = cascade._resolve_tier(scored, "keyword_contains", "found", limit=5)
    assert out["tier"] == "found" and len(out["results"]) == 1


def test_search_over_fetches_then_returns_at_most_the_limit(monkeypatch):
    asked = {}

    async def fake_cascade(db, page_id, query, category, limit, *a, **kw):
        asked["limit"] = limit
        return {"results": [{"id": str(i)} for i in range(limit)], "tier": "choose", "match_layer": "x"}
    monkeypatch.setattr(cascade, "_run_cascade", fake_cascade)
    monkeypatch.setattr(cascade.settings, "SEARCH_RESULT_CACHE_ENABLED", False)
    out = asyncio.run(cascade.search_products(None, uuid.uuid4(), "polo", limit=5))
    assert asked["limit"] == 15 and len(out["results"]) == 5


try:
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    with SessionLocal() as _db:
        _db.execute(models.Page.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False


@pytest.mark.skipif(not DB_OK, reason="needs the local test database")
def test_vector_hits_keep_the_best_variant_of_each_product():
    db = SessionLocal()
    page = models.Page(page_username=f"so{uuid.uuid4().hex[:8]}", page_password_hash=auth.hash_password("pw12345678"))
    db.add(page)
    db.commit()
    try:
        rows = [models.Product(page_id=page.id, product_name=n, group_key=g, post_link="https://e.com/p", stock=1,
                               review_status="live")
                for n, g in (("Polo (red)", "polo"), ("Polo (blue)", "polo"), ("Pant (black)", "pant"), ("Cap", None))]
        db.add_all(rows)
        db.commit()
        hits = [SimpleNamespace(product_id=str(r.id), product_name=r.product_name) for r in rows]
        kept = cascade._one_hit_per_product(db, page.id, hits)
        assert [h.product_name for h in kept] == ["Polo (red)", "Pant (black)", "Cap"]
    finally:
        db.rollback()
        db.query(models.Product).filter_by(page_id=page.id).delete()
        db.query(models.Page).filter_by(id=page.id).delete()
        db.commit()
        db.close()
