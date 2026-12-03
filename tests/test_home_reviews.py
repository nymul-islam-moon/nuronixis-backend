"""Shop reviews of Nuronixis: owners write one each, the super admin publishes, fixes spelling only, and the home
page shows them only when switched on with at least 3 published."""
import io
import uuid
from datetime import datetime, timedelta

import pytest

try:
    from fastapi.testclient import TestClient
    from PIL import Image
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

TEXT = "Orders come in while I sleep. My customers get answers right away."


def _page_token(p):
    return {"Authorization": "Bearer " + auth.create_access_token(
        {"page_id": str(p.id), "type": "page", "session_epoch": p.session_epoch or 0})}


@pytest.fixture()
def world():
    from app.modules.site.repositories import site_setting_repo
    from app.modules.site.services import review_service
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    sa = models.Admin(email=f"sa-{tag}@t.local", password=auth.hash_password("pw12345678"),
                      full_name="sa", role="super_admin", is_active=True)
    # shops 0–2 have been on Nuronixis for 20 days and are connected; shop 3 is new
    pages = [models.Page(page_username=f"rv{tag}{i}", page_password_hash=auth.hash_password("pw12345678"),
                         page_name=f"Shop {i}", is_meta_connected=True,
                         created_at=datetime.utcnow() - timedelta(days=20)) for i in range(3)]
    pages.append(models.Page(page_username=f"rv{tag}new", page_password_hash=auth.hash_password("pw12345678"),
                             page_name="New shop", is_meta_connected=True, created_at=datetime.utcnow()))
    db.add_all([sa, *pages])
    db.commit()
    old_switch = site_setting_repo.get_value(db, review_service.SWITCH_KEY)
    db.query(models.ShopReview).filter(models.ShopReview.status == "published").update({"status": "hidden"})
    db.commit()
    yield dict(db=db, c=TestClient(main.app), pages=pages[:3], new=pages[3],
               sa={"Authorization": "Bearer " + auth.create_access_token({"email": sa.email, "type": "admin"})})
    db.rollback()
    for p in pages:
        db.query(models.ShopReview).filter_by(page_id=p.id).delete()
        db.query(models.Page).filter_by(id=p.id).delete()
    db.query(models.Admin).filter_by(id=sa.id).delete()
    db.commit()
    if old_switch is None:
        site_setting_repo.delete_value(db, review_service.SWITCH_KEY)
    else:
        site_setting_repo.set_value(db, review_service.SWITCH_KEY, old_switch)
    db.close()


def _png(color=(200, 30, 30), size=(600, 400)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_owner_writes_one_review_and_each_change_waits_again(world):
    c, sa, p = world["c"], world["sa"], world["pages"][0]
    h = _page_token(p)
    assert c.get("/api/page/review", headers=h).json()["data"]["review"] is None
    assert c.put("/api/page/review", json={"stars": 6, "text": TEXT}, headers=h).status_code == 400
    assert c.put("/api/page/review", json={"stars": 5, "text": "Good"}, headers=h).status_code == 400
    r = c.put("/api/page/review", json={"stars": 5, "text": TEXT}, headers=h).json()["data"]["review"]
    assert r["status"] == "waiting" and r["shop_name"] == "Shop 0"
    c.post(f"/api/admin/site/reviews/{r['id']}/status", json={"status": "published"}, headers=sa)
    # saving again updates the same review and sends it back to waiting
    r2 = c.put("/api/page/review", json={"stars": 4, "text": TEXT}, headers=h).json()["data"]["review"]
    assert r2["id"] == r["id"] and r2["status"] == "waiting" and r2["stars"] == 4


def test_photo_is_checked_resized_and_replaced(world):
    c, p = world["c"], world["pages"][0]
    h = _page_token(p)
    files = {"file": ("a.png", _png(), "image/png")}
    assert c.post("/api/page/review/photo", files=files, headers=h).status_code == 400   # review first
    c.put("/api/page/review", json={"stars": 5, "text": TEXT}, headers=h)
    bad = c.post("/api/page/review/photo", files={"file": ("x.png", b"not an image", "image/png")}, headers=h)
    assert bad.status_code == 400
    url = c.post("/api/page/review/photo", files=files, headers=h).json()["data"]["review"]["photo_url"]
    assert url and url.startswith("/media/site/reviews/")
    img = Image.open(io.BytesIO(c.get(url).content))
    assert img.size == (320, 320) and img.format == "JPEG"
    assert c.delete("/api/page/review/photo", headers=h).json()["data"]["review"]["photo_url"] is None
    assert c.get(url).status_code == 404                                          # the old file is gone


def test_admin_fixes_spelling_only(world):
    c, sa, p = world["c"], world["sa"], world["pages"][0]
    rid = c.put("/api/page/review", json={"stars": 5, "text": "Ordres come in while I sleep."},
                headers=_page_token(p)).json()["data"]["review"]["id"]
    ok = c.put(f"/api/admin/site/reviews/{rid}", json={"text": "Orders come in while I sleep."}, headers=sa)
    assert ok.status_code == 200 and ok.json()["data"]["edited_by_admin"] is True
    other = c.put(f"/api/admin/site/reviews/{rid}", json={"text": "Best software ever, buy it today right now!"},
                  headers=sa)
    assert other.status_code == 400


def test_home_shows_reviews_only_when_on_and_at_least_three(world):
    c, sa, pages = world["c"], world["sa"], world["pages"]
    ids = [c.put("/api/page/review", json={"stars": 5, "text": TEXT}, headers=_page_token(p)).json()["data"]["review"]["id"]
           for p in pages]
    home = lambda: c.get("/api/site/home").json()["data"]["reviews"]
    c.put("/api/admin/site/reviews/switch", json={"enabled": True}, headers=sa)
    assert home() == []                                                           # none published yet
    for i in ids[:2]:
        c.post(f"/api/admin/site/reviews/{i}/status", json={"status": "published"}, headers=sa)
    assert home() == []                                                           # two are not enough
    c.post(f"/api/admin/site/reviews/{ids[2]}/status", json={"status": "published"}, headers=sa)
    shown = home()
    assert {r["id"] for r in shown} == set(ids) and "status" not in shown[0]
    c.put("/api/admin/site/reviews/switch", json={"enabled": False}, headers=sa)
    assert home() == []                                                           # switched off
    c.put("/api/admin/site/reviews/switch", json={"enabled": True}, headers=sa)
    c.post(f"/api/admin/site/reviews/{ids[0]}/status", json={"status": "hidden"}, headers=sa)
    assert home() == []
    lst = c.get("/api/admin/site/reviews", headers=sa).json()["data"]
    assert lst["enabled"] is True and lst["published"] == 2 and lst["shown_on_home"] is False
    assert c.delete(f"/api/admin/site/reviews/{ids[0]}", headers=sa).status_code == 200
    assert c.get(f"/api/admin/site/reviews/{ids[0]}", headers=sa).status_code == 404


def test_review_opens_after_14_days_and_only_for_connected_shops(world):
    c, new, old = world["c"], world["new"], world["pages"][0]
    h_new = _page_token(new)
    mine = c.get("/api/page/review", headers=h_new).json()["data"]
    assert mine["eligible"] is False and mine["eligible_at"] is not None
    refused = c.put("/api/page/review", json={"stars": 5, "text": TEXT}, headers=h_new)
    assert refused.status_code == 403
    assert c.get("/api/page/review", headers=_page_token(old)).json()["data"]["eligible"] is True


def test_review_counts_from_the_day_the_page_joined(world):
    c, db = world["c"], world["db"]
    p = world["pages"][1]
    p.is_meta_connected = False                      # not connected to Meta: still counts
    p.created_at = datetime.utcnow() - timedelta(days=15)
    db.commit()
    assert c.get("/api/page/review", headers=_page_token(p)).json()["data"]["eligible"] is True
    p.created_at = datetime.utcnow() - timedelta(days=5)
    p.is_meta_connected = True
    db.commit()
    assert c.get("/api/page/review", headers=_page_token(p)).json()["data"]["eligible"] is False


def test_only_the_super_admin_moderates(world):
    c, p = world["c"], world["pages"][0]
    assert c.get("/api/admin/site/reviews").status_code in (401, 403)
    assert c.get("/api/admin/site/reviews", headers=_page_token(p)).status_code in (401, 403)
    assert c.get("/api/page/review").status_code in (401, 403)
