"""Failed products: one line per Page for the super admin, resolved when the Page's failed list is empty."""
import uuid

import pytest

try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    from app.modules.catalog.services import failed_product_service as fps
    with SessionLocal() as _db:
        _db.execute(models.AdminNotification.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False

pytestmark = pytest.mark.skipif(not DB_OK, reason="needs the local test database")


@pytest.fixture()
def world(monkeypatch):
    monkeypatch.setattr(fps.page_account_service, "refund_product_slot", lambda *a, **k: None)
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    sa = models.Admin(email=f"fs-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="SA", role="super_admin", is_active=True)
    page = models.Page(page_username=f"fp{tag}", page_password_hash="x", page_name=f"Fail {tag}")
    db.add_all([sa, page])
    db.commit()
    hdr = {"Authorization": "Bearer " + auth.create_access_token({"email": sa.email, "type": "admin"})}
    yield dict(db=db, page=page, c=TestClient(main.app), hdr=hdr)
    db.rollback()
    db.query(models.AdminNotification).filter(models.AdminNotification.page_id == page.id).delete()
    db.query(models.FailedProduct).filter_by(page_id=page.id).delete()
    db.delete(db.get(models.Page, page.id))
    db.query(models.Admin).filter_by(id=sa.id).delete()
    db.commit()
    db.close()


def _fail(db, page, name):
    return fps.record(db, page.id, upload_id=uuid.uuid4(), product_name=name, category="rice", stage="enrichment",
                      reason="OpenAI timed out", error_type="transient")


def _line(db, page):
    return db.query(models.AdminNotification).filter_by(dedupe_key=f"failed:{page.id}").one_or_none()


def test_failures_add_up_then_clearing_the_list_resolves(world):
    db, page, c, hdr = world["db"], world["page"], world["c"], world["hdr"]
    a = _fail(db, page, "Miniket 5kg")
    _fail(db, page, "Najirshail 2kg")
    n = _line(db, page)
    assert n.title.endswith("2 products failed") and n.occurrences == 2 and n.severity == "warning"
    assert n.details["Last product"] == "Najirshail 2kg" and n.details["Reason"] == "OpenAI timed out"
    assert n.link == f"/admin/page-accounts?page={page.id}"
    assert c.delete(f"/api/admin/pages/{page.id}/failed-products/{a.id}", headers=hdr).status_code == 200
    db.refresh(n)
    assert n.resolved_at is None                                           # one is still there
    assert c.delete(f"/api/admin/pages/{page.id}/failed-products", headers=hdr).status_code == 200
    db.refresh(n)
    assert n.resolved_at is not None and n.details["Outcome"] == "Failed list cleared"
