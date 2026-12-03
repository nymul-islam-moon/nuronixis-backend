"""The welcome offer teaser: words only (EN/BN) with a switch; home banner; dashboard card for 14 days."""
import uuid
from datetime import datetime, timedelta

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


@pytest.fixture()
def world():
    from app.modules.site.repositories import site_setting_repo
    from app.modules.site.services import offer_service
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    sa = models.Admin(email=f"sa-{tag}@t.local", password=auth.hash_password("pw12345678"),
                      full_name="sa", role="super_admin", is_active=True)
    new = models.Page(page_username=f"of{tag}n", page_password_hash="x")
    old = models.Page(page_username=f"of{tag}o", page_password_hash="x", created_at=datetime.utcnow() - timedelta(days=20))
    db.add_all([sa, new, old])
    db.commit()
    saved = {k: site_setting_repo.get_value(db, v) for k, v in offer_service.KEYS.items()}
    tok = lambda p: {"Authorization": "Bearer " + auth.create_access_token(
        {"page_id": str(p.id), "type": "page", "session_epoch": p.session_epoch or 0})}
    yield dict(db=db, old_page=old, c=TestClient(main.app), new=tok(new), old=tok(old),
               sa={"Authorization": "Bearer " + auth.create_access_token({"email": sa.email, "type": "admin"})})
    for k, v in offer_service.KEYS.items():
        (site_setting_repo.delete_value(db, v) if saved[k] is None else site_setting_repo.set_value(db, v, saved[k]))
    db.query(models.Page).filter(models.Page.id.in_([new.id, old.id])).delete(synchronize_session=False)
    db.query(models.Admin).filter_by(id=sa.id).delete()
    db.commit()
    db.close()


def test_offer_switch_text_banner_and_new_shop_card(world):
    c, sa = world["c"], world["sa"]
    body = {"enabled": False, "text_en": "New shops get free messages.", "text_bn": "নতুন শপ পাচ্ছে ফ্রি মেসেজ।"}
    assert c.put("/api/admin/site/offer", json={**body, "text_bn": " "}, headers=sa).status_code == 400
    assert c.put("/api/admin/site/offer", json={**body, "text_en": "x" * 161}, headers=sa).status_code == 400
    assert c.put("/api/admin/site/offer", json=body, headers=sa).json()["data"]["enabled"] is False
    assert c.get("/api/site/home").json()["data"]["offer"] is None
    assert c.get("/api/page/welcome-offer", headers=world["new"]).json()["data"] is None
    c.put("/api/admin/site/offer", json={**body, "enabled": True}, headers=sa)
    assert c.get("/api/site/home").json()["data"]["offer"] == {"text_en": body["text_en"], "text_bn": body["text_bn"]}
    card = c.get("/api/page/welcome-offer", headers=world["new"]).json()["data"]
    assert card["text_en"] == body["text_en"] and 1 <= card["days_left"] <= 14
    assert c.get("/api/page/welcome-offer", headers=world["old"]).json()["data"] is None    # older than 14 days


def test_only_the_super_admin_sets_the_offer(world):
    c = world["c"]
    assert c.get("/api/admin/site/offer").status_code in (401, 403)
    assert c.put("/api/admin/site/offer", json={"enabled": True, "text_en": "a", "text_bn": "b"},
                 headers=world["new"]).status_code in (401, 403)


def test_journey_counts_days_from_the_day_the_page_joined(world):
    c = world["c"]
    old = c.get("/api/page/journey", headers=world["old"]).json()["data"]
    assert set(old) == {"joined_at", "days_with_us"}
    assert 20 <= old["days_with_us"] <= 22          # the old shop joined 20 days ago
    assert c.get("/api/page/journey", headers=world["new"]).json()["data"]["days_with_us"] == 1
