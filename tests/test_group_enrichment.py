"""A product with variants is enriched once: one LLM call and one embeddings request for all its rows.

Runs against the local test database (DATABASE_URL) with a stand-in OpenAI client; skipped without a database."""
import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

try:
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    from app.modules.catalog.services import batch_enrichment_orchestrator as orch
    from app.modules.catalog.services import product_upload_enrichment as enr
    with SessionLocal() as _db:
        _db.execute(models.Page.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False

pytestmark = pytest.mark.skipif(not DB_OK, reason="needs the local test database")


class FakeOpenAI:
    """Counts calls and records the prompts; `fail` makes the next N chat calls raise."""

    def __init__(self):
        self.prompts, self.embedded, self.fail = [], [], 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat))
        self.embeddings = SimpleNamespace(create=self._embed)

    def _chat(self, **kw):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("openai is down")
        self.prompts.append(kw["messages"][-1]["content"])
        body = {"resolved_vertical": "general_mixed", "product_type_synonyms": ["rice", "চাল", "chal"],
                "synonyms_english": ["rice"], "keywords": ["rice"], "use_cases": ["daily meal"],
                "profile": {"kind": "rice", "kind_bn": "চাল", "kind_banglish": "chal", "parent_kind": "grain",
                            "group": "food", "food_state": "ingredient", "meals": ["lunch"], "uses": ["cooking"],
                            "search_terms": ["rice", "chal", "চাল"]}}
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=300),
                               choices=[SimpleNamespace(finish_reason="stop",
                                                        message=SimpleNamespace(content=json.dumps(body)))])

    def _embed(self, **kw):
        self.embedded.append(list(kw["input"]))
        data = [SimpleNamespace(index=i, embedding=[0.001 * (i + 1)] * 1536) for i in range(len(kw["input"]))]
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=300), data=data)


@pytest.fixture()
def world(monkeypatch):
    fake = FakeOpenAI()
    monkeypatch.setattr(enr, "get_client", lambda: fake)
    monkeypatch.setattr(enr, "acquire_llm_sync", lambda: None)
    monkeypatch.setattr(enr, "acquire_embed_sync", lambda: None)

    async def no_sleep(_s):
        return None
    monkeypatch.setattr(orch.asyncio, "sleep", no_sleep)

    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    page = models.Page(page_username=f"ge{tag}", page_password_hash=auth.hash_password("pw12345678"))
    size = models.AttributeType(key=f"size_{tag}", name="Size")
    db.add_all([page, size])
    db.commit()
    w = SimpleNamespace(db=db, page=page, size=size.key, fake=fake)

    def add(name, value=None, status="processing", base=None):
        base = base or name
        p = models.Product(page_id=page.id, product_name=f"{base} ({value})" if value else name, base_name=base,
                           group_key=base.lower() if value else None, variant_attrs={size.key: value} if value else {},
                           post_link="https://example.com/p", stock=5, price=100, review_status=status,
                           category="grocery", description="Fine rice from Dinajpur")
        db.add(p)
        db.commit()
        return p
    w.add = add

    def job(rows):
        from app.modules.catalog.services import job_tracker_service
        return job_tracker_service.create_job(db, "admin_approve", page.id, [r.id for r in rows], None).id
    w.job = job
    yield w
    db.rollback()
    ids = [p.id for p in db.query(models.Product).filter_by(page_id=page.id)]
    db.query(models.FailedProduct).filter(models.FailedProduct.upload_id.in_(ids)).delete(synchronize_session=False)
    db.query(models.JobTracker).filter_by(page_id=page.id).delete()
    db.query(models.Product).filter_by(page_id=page.id).delete()
    db.query(models.Page).filter_by(id=page.id).delete()
    db.query(models.AttributeType).filter_by(key=size.key).delete()
    db.commit()
    db.close()


def _fresh(w, product):
    w.db.expire_all()
    return w.db.get(models.Product, product.id)


def test_three_variants_are_enriched_with_one_llm_call_and_one_embedding_request(world):
    w = world
    rows = [w.add("Miniket Rice", v) for v in ("1kg", "2kg", "3kg")]
    done = enr.enrich_group(w.db, [r.id for r in rows])
    assert len(done) == 3
    assert len(w.fake.prompts) == 1 and len(w.fake.embedded) == 1
    prompt = w.fake.prompts[0]
    assert "Product: Miniket Rice\n" in prompt and "Options: Size: 1kg, 2kg, 3kg" in prompt
    fresh = [_fresh(w, r) for r in rows]
    assert {r.review_status for r in fresh} == {"live"}
    assert len({tuple(r.vec_identity) for r in fresh}) == 1                      # one product, one set of vectors
    assert all("1kg, 2kg, 3kg" in r.full_text and "rice" in r.identity_text.lower() for r in fresh)
    assert sum(r.cost_usd for r in fresh) > 0 and len({r.cost_usd for r in fresh}) == 1   # cost split evenly
    assert {r.price for r in fresh} == {100} and {r.stock for r in fresh} == {5}          # per-variant data kept


def test_a_new_variant_re_enriches_the_product_once_and_its_live_rows_follow(world):
    w = world
    live = [w.add("Miniket Rice", v, status="live") for v in ("1kg", "2kg")]
    new = w.add("Miniket Rice", "5kg")
    assert enr.enrich_product(w.db, new.id) is not None
    assert len(w.fake.prompts) == 1 and "Size: 1kg, 2kg, 5kg" in w.fake.prompts[0]
    for r in live + [new]:
        assert "5kg" in _fresh(w, r).full_text


def test_a_product_without_variants_is_enriched_as_before(world):
    w = world
    sugar = w.add("White Sugar")
    assert enr.enrich_product(w.db, sugar.id) is not None
    assert "Options:" not in w.fake.prompts[0] and "Product: White Sugar\n" in w.fake.prompts[0]
    assert _fresh(w, sugar).review_status == "live"


def test_a_batch_makes_one_llm_call_per_product(world):
    w = world
    rows = [w.add("Miniket Rice", v) for v in ("1kg", "2kg", "3kg")] + [w.add("Polo Tshirt", c) for c in ("red", "blue")] \
        + [w.add("White Sugar")]
    stats = asyncio.run(orch.BatchEnrichmentOrchestrator(w.db).enrich_batch(rows, w.job(rows), max_retries=0))
    assert stats == {"completed": 6, "failed": 0}
    assert len(w.fake.prompts) == 3 and len(w.fake.embedded) == 3


def test_a_failed_call_is_retried_and_only_then_marked_failed(world):
    w = world
    rows = [w.add("Miniket Rice", v) for v in ("1kg", "2kg")]
    w.fake.fail = 1                                                              # first try fails, the retry works
    stats = asyncio.run(orch.BatchEnrichmentOrchestrator(w.db).enrich_batch(rows, w.job(rows), max_retries=1))
    assert stats == {"completed": 2, "failed": 0}
    assert {_fresh(w, r).review_status for r in rows} == {"live"}

    more = [w.add("Basmati Rice", v) for v in ("1kg", "5kg")]
    w.fake.fail = 5
    stats = asyncio.run(orch.BatchEnrichmentOrchestrator(w.db).enrich_batch(more, w.job(more), max_retries=1))
    assert stats == {"completed": 0, "failed": 2}
    assert {_fresh(w, r).review_status for r in more} == {"failed"}
    assert w.db.query(models.FailedProduct).filter(models.FailedProduct.upload_id.in_([r.id for r in more])).count() == 2
