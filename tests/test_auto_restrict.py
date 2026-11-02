"""Automatic restriction of customers who send 5 pointless messages: the count, the 20-customer limit,
the 6-hour static message and the owner deleting the row. Needs the local test database and Redis."""
import uuid
from datetime import timedelta

import pytest

try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    from app.integrations import customer_behavior as behavior
    from app.modules.customers.services import flag_service
    with SessionLocal() as _db:
        _db.execute(models.Page.__table__.select().limit(1))
    behavior._redis().ping()
    OK = True
except Exception:  # noqa: BLE001
    OK = False

pytestmark = pytest.mark.skipif(not OK, reason="needs the local test database and Redis")


@pytest.fixture()
def page():
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    p = models.Page(page_username=f"ar{tag}", page_password_hash=auth.hash_password("pw12345678"))
    db.add(p)
    db.commit()
    yield db, p
    db.rollback()
    db.query(models.FlaggedCustomer).filter_by(page_id=p.id).delete()
    db.query(models.Page).filter_by(id=p.id).delete()
    db.commit()
    db.close()


def _waste(p, psid, n, label="off_topic"):
    return [behavior.note_waste(p.id, psid, label) for _ in range(n)]


def test_only_pointless_labels_count_and_an_order_clears_the_count(page):
    db, p = page
    assert behavior.note_waste(p.id, "c1", "shopping") == 0 and behavior.note_waste(p.id, "c1", "browsing") == 0
    assert _waste(p, "c1", 3) == [1, 2, 3]
    assert behavior.note_waste(p.id, "c1", "teasing") == 4
    behavior.record(p.id, "c1", "order_approved")
    assert behavior.note_waste(p.id, "c1", "off_topic") == 1
    ttl = behavior._redis().ttl(behavior._key("waste", p.id, "c1"))
    assert 0 < ttl <= behavior.WASTE_WINDOW_SECONDS
    behavior.forget(p.id, "c1")


def test_restriction_limit_static_notice_and_owner_delete(page):
    db, p = page
    assert flag_service.auto_restrict(db, p.id, "bad1") is True
    assert flag_service.auto_restrict(db, p.id, "bad1") is False          # already restricted
    assert flag_service.is_flagged(db, p.id, "bad1", count=False)
    # the static message goes out once, then not again for 6 hours
    assert flag_service.notice_due(db, p.id, "bad1") is True
    assert flag_service.notice_due(db, p.id, "bad1") is False
    row = db.query(models.FlaggedCustomer).filter_by(page_id=p.id, psid="bad1").one()
    row.last_notice_at = row.last_notice_at - timedelta(hours=7)
    db.commit()
    assert flag_service.notice_due(db, p.id, "bad1") is True
    # an owner flag never gets the static message
    flag_service.flag(db, p.id, days=3, note=None, psid="byhand")
    assert flag_service.notice_due(db, p.id, "byhand") is False
    # the list holds 20 automatic restrictions; the 21st customer is not added
    for i in range(2, flag_service.AUTO_LIMIT + 1):
        assert flag_service.auto_restrict(db, p.id, f"bad{i}") is True
    assert flag_service.auto_count(db, p.id) == flag_service.AUTO_LIMIT
    assert flag_service.auto_restrict(db, p.id, "one-too-many") is False
    assert not flag_service.is_flagged(db, p.id, "one-too-many", count=False)

    # the page panel shows the list state, and deleting a row makes the bot answer again
    c = TestClient(main.app)
    hdr = {"Authorization": "Bearer " + auth.create_access_token(
        {"page_id": str(p.id), "type": "page", "session_epoch": p.session_epoch or 0})}
    data = c.get("/api/page/flags", headers=hdr).json()["data"]
    assert data["restricted_full"] is True and data["restricted_limit"] == 20 and data["restricted_count"] == 20
    auto_row = next(i for i in data["items"] if i["source"] == "auto")
    assert auto_row["days_left"] is None and auto_row["ends_at"] is None
    _waste(p, auto_row_psid := db.get(models.FlaggedCustomer, uuid.UUID(auto_row["id"])).psid, 5)
    assert c.delete(f"/api/page/flags/{auto_row['id']}", headers=hdr).status_code == 200
    assert not flag_service.is_flagged(db, p.id, auto_row_psid, count=False)
    assert behavior.note_waste(p.id, auto_row_psid, "off_topic") == 1       # the count started over
    assert c.get("/api/page/flags", headers=hdr).json()["data"]["restricted_full"] is False
    for i in range(1, 21):
        behavior.forget(p.id, f"bad{i}")
    behavior.forget(p.id, auto_row_psid)
