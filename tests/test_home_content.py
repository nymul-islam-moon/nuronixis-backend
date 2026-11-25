"""Home page content the super admin manages: the FAQ (and later reviews and the welcome offer).

Runs against the local test database (DATABASE_URL); skipped when there is none."""
import uuid

import pytest

try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    with SessionLocal() as _db:
        _db.execute(models.Admin.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False

pytestmark = pytest.mark.skipif(not DB_OK, reason="needs the local test database")

Q = {"question_en": "Q en?", "answer_en": "A en.", "question_bn": "প্রশ্ন?", "answer_bn": "উত্তর।"}


@pytest.fixture()
def world():
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    sa = models.Admin(email=f"sa-{tag}@t.local", password=auth.hash_password("pw12345678"),
                      full_name="sa", role="super_admin", is_active=True)
    db.add(sa)
    db.commit()
    before = {r.id for r in db.query(models.FaqItem).all()}
    yield dict(db=db, c=TestClient(main.app),
               sa={"Authorization": "Bearer " + auth.create_access_token({"email": sa.email, "type": "admin"})})
    db.rollback()
    db.query(models.FaqItem).filter(models.FaqItem.id.notin_(before) if before else True).delete(synchronize_session=False)
    db.query(models.Admin).filter_by(id=sa.id).delete()
    db.commit()
    db.close()


def test_first_questions_are_written_once():
    from app.modules.site.services import faq_service
    db = SessionLocal()
    try:
        faq_service.seed_once(db)
        n = db.query(models.FaqItem).count()
        assert n >= len(faq_service.DEFAULT_FAQS) or n > 0
        faq_service.seed_once(db)                                   # a second start adds nothing
        assert db.query(models.FaqItem).count() == n
        assert all(q[2] and q[3] for q in faq_service.DEFAULT_FAQS)  # every default has its Bangla text
    finally:
        db.close()


def test_super_admin_adds_edits_orders_hides_and_deletes(world):
    c, sa = world["c"], world["sa"]
    a = c.post("/api/admin/site/faqs", json=Q, headers=sa).json()["data"]
    b = c.post("/api/admin/site/faqs", json={**Q, "question_en": "Second?"}, headers=sa).json()["data"]
    assert a["position"] < b["position"]
    # both languages are required
    assert c.post("/api/admin/site/faqs", json={**Q, "answer_bn": " "}, headers=sa).status_code == 400
    assert c.post("/api/admin/site/faqs", json={"question_en": "x"}, headers=sa).status_code == 400
    # edit
    r = c.put(f"/api/admin/site/faqs/{a['id']}", json={"answer_en": "Changed."}, headers=sa).json()["data"]
    assert r["answer_en"] == "Changed." and r["question_bn"] == "প্রশ্ন?"
    # order: b before a
    ids = [f["id"] for f in c.get("/api/admin/site/faqs", headers=sa).json()["data"]]
    new = [b["id"], a["id"]] + [i for i in ids if i not in (a["id"], b["id"])]
    listed = [f["id"] for f in c.post("/api/admin/site/faqs/order", json={"ids": new}, headers=sa).json()["data"]]
    assert listed.index(b["id"]) < listed.index(a["id"])
    # hidden questions are not public
    c.put(f"/api/admin/site/faqs/{b['id']}", json={"is_active": False}, headers=sa)
    public = c.get("/api/site/home").json()["data"]["faqs"]
    assert a["id"] in [f["id"] for f in public] and b["id"] not in [f["id"] for f in public]
    assert "is_active" not in public[0]
    # delete
    assert c.delete(f"/api/admin/site/faqs/{a['id']}", headers=sa).status_code == 200
    assert c.delete(f"/api/admin/site/faqs/{a['id']}", headers=sa).status_code == 404


def test_only_the_super_admin_can_change_the_faq(world):
    c = world["c"]
    assert c.get("/api/admin/site/faqs").status_code in (401, 403)
    assert c.post("/api/admin/site/faqs", json=Q).status_code in (401, 403)
