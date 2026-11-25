"""Admin page lists load accounts and slot counts in bulk: the query count must not grow with the number of pages."""
import uuid

import pytest

try:
    from fastapi.testclient import TestClient
    from sqlalchemy import event
    import app.main as main
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal, engine
    with SessionLocal() as _db:
        _db.execute(models.Admin.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False

pytestmark = pytest.mark.skipif(not DB_OK, reason="needs the local test database")


def test_admin_lists_do_not_query_per_page():
    from app.modules.pages.services import page_service
    db = SessionLocal()
    sa = models.Admin(email=f"lq-{uuid.uuid4().hex[:6]}@t.local", password=auth.hash_password("pw12345678"),
                      full_name="x", role="super_admin", is_active=True)
    db.add(sa); db.commit()
    c = TestClient(main.app)
    h = {"Authorization": "Bearer " + auth.create_access_token({"email": sa.email, "type": "admin"})}
    count = {"n": 0}

    def _c(*a, **k):
        count["n"] += 1
    made = []

    def measure(ep):
        c.get(ep, headers=h)
        count["n"] = 0
        event.listen(engine, "before_cursor_execute", _c)
        try:
            assert c.get(ep, headers=h).status_code == 200
        finally:
            event.remove(engine, "before_cursor_execute", _c)
        return count["n"]
    try:
        for ep in ("/api/admin/pages", "/api/admin/pages/subscriptions"):
            while len(made) < 3:
                p = models.Page(page_username=f"lq{uuid.uuid4().hex[:8]}", page_name="L", page_password_hash="x")
                db.add(p); db.commit(); db.add(models.PageAccount(page_id=p.id)); db.commit(); made.append(p)
            few = measure(ep)
            while len(made) < 15:
                p = models.Page(page_username=f"lq{uuid.uuid4().hex[:8]}", page_name="L", page_password_hash="x")
                db.add(p); db.commit(); db.add(models.PageAccount(page_id=p.id)); db.commit(); made.append(p)
            many = measure(ep)
            assert many == few, f"{ep}: {few} queries with fewer pages, {many} with more"
    finally:
        for p in made:
            page_service.delete_page(db, p.id)
        db.query(models.Admin).filter_by(id=sa.id).delete(); db.commit(); db.close()
