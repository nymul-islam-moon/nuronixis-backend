"""The Page owner edits or deletes a whole product: values as chips, merging a misspelled product into the right one.

Runs against the local test database (DATABASE_URL); skipped when there is none."""
import pytest

from test_product_variants import DB_OK, _attr, _body, world  # noqa: F401 — world is a fixture

if DB_OK:
    from app import models

pytestmark = pytest.mark.skipif(not DB_OK, reason="needs the local test database")


def _upload(w, name, key, values, price=100):
    r = w["c"].post("/api/page/uploads", headers=w["pg"],
                    json=_body(w, name, [{"attrs": {key: v}, "price": price, "stock": 3} for v in values]))
    assert r.status_code == 200, r.text
    return r.json()["data"]["items"]


def _save(w, row_id, name, key, variants, **extra):
    body = {"product_name": name, "post_link": "https://example.com/p", "category": "fashion", **extra,
            "variants": [{"attrs": {key: v.pop("value")}, **v} for v in variants]}
    return w["c"].put(f"/api/page/uploads/{row_id}/group", json=body, headers=w["pg"])


def _rows(w, base):
    w["db"].expire_all()
    return (w["db"].query(models.Product)
            .filter(models.Product.page_id == w["page_id"], models.Product.base_name == base).all())


def test_a_misspelled_product_renamed_joins_the_right_product(world):
    w = world
    colour = _attr(w, f"Colour {w['tag']}")
    _upload(w, "Polo Tshirt", colour, ["red", "blue"])
    typo = _upload(w, "Polo Tshrt", colour, ["green"])[0]
    r = _save(w, typo["id"], "polo tshirt", colour, [{"id": typo["id"], "value": "green", "price": 120, "stock": 2}])
    assert r.status_code == 200, r.text
    assert {p["product_name"] for p in r.json()["data"]} == {"Polo Tshirt (red)", "Polo Tshirt (blue)", "Polo Tshirt (green)"}
    assert _rows(w, "Polo Tshrt") == [] and len(_rows(w, "Polo Tshirt")) == 3
    listed = w["c"].get("/api/page/uploads", headers=w["pg"]).json()["data"]
    assert len({p["group_key"] for p in listed}) == 1                 # one product, three variants


def test_a_value_the_product_already_has_is_refused(world):
    w = world
    colour = _attr(w, f"Colour {w['tag']}")
    _upload(w, "Polo Tshirt", colour, ["red"])
    typo = _upload(w, "Polo Tshrt", colour, ["Red"])[0]
    r = _save(w, typo["id"], "Polo Tshirt", colour, [{"id": typo["id"], "value": "Red"}])
    assert r.status_code == 400 and 'already has the variant "Red"' in r.json()["message"]
    assert len(_rows(w, "Polo Tshrt")) == 1                           # nothing changed


def test_values_are_added_changed_and_removed_in_one_save(world):
    w = world
    colour = _attr(w, f"Colour {w['tag']}")
    red, blue = _upload(w, "Polo Tshirt", colour, ["red", "blue"])
    r = _save(w, red["id"], "Polo Tshirt", colour, [
        {"id": red["id"], "value": "red", "price": 150, "stock": 9},
        {"value": "yellow", "price": 130, "stock": 1},
        {"value": "blue", "price": 99, "stock": 4},                    # re-added without its id: the row is reused
    ], description="Cotton polo")
    assert r.status_code == 200, r.text
    rows = {p.variant_attrs[colour]: p for p in _rows(w, "Polo Tshirt")}
    assert set(rows) == {"red", "yellow", "blue"}
    assert float(rows["red"].price) == 150 and rows["red"].stock == 9 and rows["red"].description == "Cotton polo"
    assert str(rows["blue"].id) == blue["id"] and float(rows["blue"].price) == 99
    r = _save(w, red["id"], "Polo Tshirt", colour, [{"id": red["id"], "value": "red", "price": 150, "stock": 9}])
    assert r.status_code == 200 and len(_rows(w, "Polo Tshirt")) == 1


def test_rows_in_review_stay_and_block_a_rename(world):
    w = world
    colour = _attr(w, f"Colour {w['tag']}")
    red, blue = _upload(w, "Polo Tshirt", colour, ["red", "blue"])
    assert w["c"].post(f"/api/page/uploads/{red['id']}/submit-for-review", headers=w["pg"]).status_code == 200
    renamed = _save(w, blue["id"], "Polo Shirt", colour, [{"id": blue["id"], "value": "blue"}])
    assert renamed.status_code == 409 and "in review or live" in renamed.json()["message"]
    locked = _save(w, blue["id"], "Polo Tshirt", colour, [{"id": red["id"], "value": "red"}])
    assert locked.status_code == 400
    ok = _save(w, blue["id"], "Polo Tshirt", colour, [{"id": blue["id"], "value": "navy", "stock": 2}])
    assert ok.status_code == 200, ok.text
    assert {p.variant_attrs[colour]: p.review_status for p in _rows(w, "Polo Tshirt")} == {"red": "submitted", "navy": "pending"}


def test_a_plain_product_is_edited_and_a_whole_product_deleted(world):
    w = world
    c = w["c"]
    sugar = c.post("/api/page/uploads", json=_body(w, "Sugar"), headers=w["pg"]).json()["data"]
    r = c.put(f"/api/page/uploads/{sugar['id']}/group", headers=w["pg"],
              json={"product_name": "White Sugar", "post_link": "https://example.com/s", "price": 140, "stock": 7})
    assert r.status_code == 200 and r.json()["data"][0]["product_name"] == "White Sugar"
    colour = _attr(w, f"Colour {w['tag']}")
    red, _blue = _upload(w, "Polo Tshirt", colour, ["red", "blue"])
    w["db"].query(models.Product).filter_by(id=red["id"]).update({"review_status": "live"})
    w["db"].commit()
    gone = c.delete(f"/api/page/uploads/{red['id']}/group", headers=w["pg"])
    assert gone.status_code == 200 and gone.json()["data"]["deleted"] == 1
    assert [p.review_status for p in _rows(w, "Polo Tshirt")] == ["live"]          # the live variant stays
