"""Product variants: attribute names, variant rows, group-based plan slots and short codes.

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


@pytest.fixture()
def world():
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    sa = models.Admin(email=f"sa-{tag}@t.local", password=auth.hash_password("pw12345678"),
                      full_name="sa", role="super_admin", is_active=True)
    page = models.Page(page_username=f"vp{tag}", page_password_hash=auth.hash_password("pw12345678"))
    db.add_all([sa, page])
    db.commit()
    db.add(models.PageAccount(page_id=page.id, product_slots_purchased=2, messages_remaining=100))
    db.commit()
    page_tok = auth.create_access_token({"page_id": str(page.id), "type": "page", "session_epoch": page.session_epoch or 0})
    ctx = dict(db=db, tag=tag, c=TestClient(main.app), page_id=page.id,
               sa={"Authorization": "Bearer " + auth.create_access_token({"email": sa.email, "type": "admin"})},
               pg={"Authorization": "Bearer " + page_tok}, keys=[])
    yield ctx
    db.rollback()
    db.query(models.ProductCode).filter_by(page_id=page.id).delete()
    db.query(models.Product).filter_by(page_id=page.id).delete()
    db.query(models.PageAccount).filter_by(page_id=page.id).delete()
    db.query(models.Page).filter_by(id=page.id).delete()
    db.query(models.AttributeType).filter(models.AttributeType.key.in_(ctx["keys"])).delete(synchronize_session=False)
    db.query(models.Admin).filter_by(id=sa.id).delete()
    db.commit()
    db.close()


def _attr(w, name):
    r = w["c"].post("/api/admin/attributes", json={"name": name}, headers=w["sa"])
    assert r.status_code == 200, r.text
    w["keys"].append(r.json()["data"]["key"])
    return r.json()["data"]["key"]


def _body(w, name, variants=None, **extra):
    body = {"product_name": name, "post_link": "https://example.com/p", "category": "grocery", "price": 100,
            "stock": 5, **extra}
    if variants is not None:
        body["variants"] = variants
    return body


def test_admin_manages_attribute_names_and_page_owner_reads_them(world):
    w, c = world, world["c"]
    size = _attr(w, f"Size {w['tag']}")
    assert c.post("/api/admin/attributes", json={"name": f"Size {w['tag']}"}, headers=w["sa"]).status_code == 409
    assert c.post("/api/admin/attributes", json={"name": "  "}, headers=w["sa"]).status_code == 400
    assert c.get("/api/admin/attributes", headers=w["pg"]).status_code in (401, 403)       # admins only
    aid = next(a["id"] for a in c.get("/api/admin/attributes", headers=w["sa"]).json()["data"]["items"] if a["key"] == size)
    assert c.put(f"/api/admin/attributes/{aid}", json={"is_active": False}, headers=w["sa"]).json()["data"]["is_active"] is False
    assert size not in [a["key"] for a in c.get("/api/page/attributes", headers=w["pg"]).json()["data"]["items"]]
    c.put(f"/api/admin/attributes/{aid}", json={"is_active": True}, headers=w["sa"])
    assert size in [a["key"] for a in c.get("/api/page/attributes", headers=w["pg"]).json()["data"]["items"]]


def test_variants_become_rows_of_one_group_with_one_code_and_one_slot(world):
    w, c = world, world["c"]
    size, colour = _attr(w, f"Size {w['tag']}"), _attr(w, f"Colour {w['tag']}")
    variants = [{"attrs": {size: "1kg"}, "price": 75, "stock": 10},
                {"attrs": {size: "2kg"}, "price": 150, "stock": 4},
                {"attrs": {size: "5kg", colour: "Red"}, "price": 370, "stock": 2}]
    r = c.post("/api/page/uploads", json=_body(w, "Miniket Rice", variants), headers=w["pg"])
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert [i["product_name"] for i in data["items"]] == ["Miniket Rice (1kg)", "Miniket Rice (2kg)", "Miniket Rice (5kg, Red)"]
    assert {i["base_name"] for i in data["items"]} == {"Miniket Rice"} and data["code"] == 101
    assert w["db"].query(models.Product).filter_by(page_id=w["page_id"]).count() == 3
    # three variants hold ONE slot of the two the plan has
    assert c.post("/api/page/uploads", json=_body(w, "Soybean Oil"), headers=w["pg"]).status_code == 200
    third = c.post("/api/page/uploads", json=_body(w, "Sugar"), headers=w["pg"])
    assert third.status_code == 409 and "slot" in third.json()["message"].lower()
    # a new variant on an existing group needs no slot, and the group keeps its code
    more = c.post("/api/page/uploads", json=_body(w, "Miniket Rice", [{"attrs": {size: "10kg"}, "price": 700, "stock": 1}]), headers=w["pg"])
    assert more.status_code == 200 and more.json()["data"]["code"] == 101
    listed = c.get("/api/page/uploads", headers=w["pg"]).json()["data"]
    assert {p["code"] for p in listed if p["base_name"] == "Miniket Rice"} == {101}
    assert {p["code"] for p in listed if p["base_name"] == "Soybean Oil"} == {102}


def test_variant_rules(world):
    w, c = world, world["c"]
    size = _attr(w, f"Size {w['tag']}")
    ok = lambda v: c.post("/api/page/uploads", json=_body(w, f"Tee {w['tag']}", v), headers=w["pg"])
    assert ok([{"attrs": {"nope": "x"}}]).status_code == 400                           # unknown attribute
    assert ok([{"attrs": {size: "  "}}]).status_code == 400                            # empty value
    assert ok([{"attrs": {size: "M"}}, {"attrs": {size: "m"}}]).status_code == 400     # same variant twice
    assert ok([{"attrs": {size: "x" * 41}}]).status_code == 400                        # value too long
    assert ok([{"attrs": {size: str(i)}} for i in range(31)]).status_code == 400       # too many
    assert ok([]).status_code in (400, 200)                                            # empty list is a plain product
    plain = c.post("/api/page/uploads", json=_body(w, f"Tea {w['tag']}"), headers=w["pg"])
    assert plain.status_code == 200
    dup = c.post("/api/page/uploads", json=_body(w, f"Tea {w['tag']}"), headers=w["pg"])
    assert dup.status_code == 409                                                       # same name twice


def test_editing_a_variant_renames_it_from_its_values(world):
    w, c = world, world["c"]
    size = _attr(w, f"Size {w['tag']}")
    r = c.post("/api/page/uploads", json=_body(w, "Basmati", [{"attrs": {size: "1kg"}, "price": 90, "stock": 3}]), headers=w["pg"])
    pid = r.json()["data"]["items"][0]["id"]
    e = c.patch(f"/api/page/uploads/{pid}", json=_body(w, "ignored", variant_attrs={size: "2kg"}, price=180), headers=w["pg"])
    assert e.status_code == 200, e.text
    assert e.json()["data"]["product_name"] == "Basmati (2kg)" and e.json()["data"]["base_name"] == "Basmati"
