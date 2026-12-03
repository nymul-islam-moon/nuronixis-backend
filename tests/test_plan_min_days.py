"""A plan can carry one rule: shown only to Pages that have been with us at least N days.
Owners see the plans they qualify for; the home page no longer lists any price."""
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app import models
from app.core import auth
from app.core.database import SessionLocal


@pytest.fixture()
def world():
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    sa = models.Admin(email=f"pm-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="x",
                      role="super_admin", is_active=True)
    shops = {}
    for name, days in (("new", 5), ("old", 400)):
        shops[name] = models.Page(page_username=f"pm{tag}{name}", page_name=f"Shop {name}",
                                  page_password_hash=auth.hash_password("pw12345678"),
                                  created_at=datetime.utcnow() - timedelta(days=days))
    db.add_all([sa, *shops.values()])
    db.commit()
    hdr = lambda p: {"Authorization": "Bearer " + auth.create_access_token(
        {"page_id": str(p.id), "type": "page", "session_epoch": p.session_epoch or 0})}
    ctx = dict(db=db, c=TestClient(main.app), tag=tag, sa={"Authorization": "Bearer " + auth.create_access_token({"email": sa.email, "type": "admin"})},
               new=hdr(shops["new"]), old=hdr(shops["old"]), codes=[])
    yield ctx
    db.rollback()
    for code in ctx["codes"]:
        db.query(models.BundlePack).filter_by(code=code).delete()
    for p in shops.values():
        db.query(models.Page).filter_by(id=p.id).delete()
    db.query(models.Admin).filter_by(id=sa.id).delete()
    db.commit()
    db.close()


def _plan(w, name, **extra):
    body = {"name": f"{name} {w['tag']}", "price_bdt": 500, "duration_days": 30, "base_messages": 1000, "max_products": 10, **extra}
    r = w["c"].post("/api/admin/bundle-packs", json=body, headers=w["sa"])
    assert r.status_code in (200, 201), r.text
    code = r.json()["data"]["code"]
    w["codes"].append(code)
    return r.json()["data"]


def _names(w, who):
    r = w["c"].get("/api/page/bundle-packs", headers=w[who])
    assert r.status_code == 200, r.text
    return {p["name"] for p in r.json()["data"]}


def test_a_plan_with_a_min_days_rule_is_shown_only_to_pages_that_have_been_with_us_long_enough(world):
    w = world
    everyone = _plan(w, "Everyone")
    year = _plan(w, "OneYear", min_days_with_us=365)
    assert year["min_days_with_us"] == 365 and everyone["min_days_with_us"] is None
    assert _names(w, "old") >= {everyone["name"], year["name"]}
    assert everyone["name"] in _names(w, "new") and year["name"] not in _names(w, "new")


def test_hidden_or_inactive_plans_stay_hidden_and_the_rule_can_be_changed_or_removed(world):
    w = world
    p = _plan(w, "Rule", min_days_with_us=30)
    assert p["name"] not in _names(w, "new")
    r = w["c"].patch(f"/api/admin/bundle-packs/{p['id']}", json={"min_days_with_us": 3}, headers=w["sa"])
    assert r.status_code == 200 and r.json()["data"]["min_days_with_us"] == 3
    assert p["name"] in _names(w, "new")                                   # now 5 days >= 3
    w["c"].patch(f"/api/admin/bundle-packs/{p['id']}", json={"show_on_home": False}, headers=w["sa"])
    assert p["name"] not in _names(w, "new") and p["name"] not in _names(w, "old")


def test_the_rule_must_be_a_positive_number_of_days(world):
    r = world["c"].post("/api/admin/bundle-packs", json={"name": "Bad", "price_bdt": 1, "duration_days": 1, "base_messages": 1,
                                                          "max_products": 1, "min_days_with_us": 0}, headers=world["sa"])
    assert r.status_code == 422


def test_the_home_page_no_longer_has_a_public_price_list(world):
    assert world["c"].get("/api/public/bundle-packs").status_code in (401, 404)
