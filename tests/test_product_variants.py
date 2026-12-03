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


def test_an_unused_attribute_can_be_deleted_and_its_name_is_free_again(world):
    w, c = world, world["c"]
    name = f"Fabric {w['tag']}"
    key = _attr(w, name)
    aid = next(a["id"] for a in c.get("/api/admin/attributes", headers=w["sa"]).json()["data"]["items"] if a["key"] == key)
    assert c.delete(f"/api/admin/attributes/{aid}", headers=w["pg"]).status_code in (401, 403)       # admins only
    assert c.delete(f"/api/admin/attributes/{aid}", headers=w["sa"]).status_code == 200
    assert key not in [a["key"] for a in c.get("/api/admin/attributes", headers=w["sa"]).json()["data"]["items"]]
    assert c.delete(f"/api/admin/attributes/{aid}", headers=w["sa"]).status_code == 404
    assert c.post("/api/admin/attributes", json={"name": name}, headers=w["sa"]).status_code == 200   # the name is free again


def test_an_attribute_used_by_products_cannot_be_deleted(world):
    w, c = world, world["c"]
    size = _attr(w, f"Size {w['tag']}")
    aid = next(a["id"] for a in c.get("/api/admin/attributes", headers=w["sa"]).json()["data"]["items"] if a["key"] == size)
    r = c.post("/api/page/uploads", json=_body(w, "Miniket Rice", [{"attrs": {size: "1kg"}, "price": 75, "stock": 1},
                                                                   {"attrs": {size: "2kg"}, "price": 150, "stock": 1}]), headers=w["pg"])
    assert r.status_code == 200, r.text
    refused = c.delete(f"/api/admin/attributes/{aid}", headers=w["sa"])
    assert refused.status_code == 409 and "used by 1 product," in refused.json()["message"]   # 2 variants, 1 product and "Switch it off" in refused.json()["message"]
    assert any(a["key"] == size for a in c.get("/api/admin/attributes", headers=w["sa"]).json()["data"]["items"])
    assert w["db"].query(models.Product).filter_by(page_id=w["page_id"]).count() == 2          # the products are untouched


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
    rice_ids = [i["id"] for i in data["items"]]
    # uploads may go over the plan (2 slots); sending for review may not
    oil = c.post("/api/page/uploads", json=_body(w, "Soybean Oil"), headers=w["pg"])
    sugar = c.post("/api/page/uploads", json=_body(w, "Sugar"), headers=w["pg"])
    assert oil.status_code == 200 and sugar.status_code == 200
    everything = rice_ids + [oil.json()["data"]["id"], sugar.json()["data"]["id"]]
    refused = c.post("/api/page/uploads/bulk-submit", json={"upload_ids": everything}, headers=w["pg"])
    assert refused.status_code == 409 and "need 3" in refused.json()["message"] and "2 free" in refused.json()["message"]
    assert w["db"].query(models.Product).filter_by(page_id=w["page_id"], review_status="pending").count() == 5
    # three variants hold ONE slot of the two the plan has
    sent = c.post("/api/page/uploads/bulk-submit", json={"upload_ids": everything[:4]}, headers=w["pg"])
    assert sent.status_code == 200 and sent.json()["data"]["submitted_count"] == 4
    assert c.get("/api/page/subscription", headers=w["pg"]).json()["data"]["product_slots_used"] == 2
    one_more = c.post(f"/api/page/uploads/{sugar.json()['data']['id']}/submit-for-review", headers=w["pg"])
    assert one_more.status_code == 409 and "0 free" in one_more.json()["message"]
    # a new variant on an existing group needs no slot, and the group keeps its code
    more = c.post("/api/page/uploads", json=_body(w, "Miniket Rice", [{"attrs": {size: "10kg"}, "price": 700, "stock": 1}]), headers=w["pg"])
    assert more.status_code == 200 and more.json()["data"]["code"] == 101
    assert c.post(f"/api/page/uploads/{more.json()['data']['id']}/submit-for-review", headers=w["pg"]).status_code == 200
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


def test_the_waiting_list_is_capped_at_the_slots_plus_headroom(world):
    from app.modules.catalog.services import slot_service
    w, c = world, world["c"]
    limit = 2 + slot_service.PENDING_HEADROOM
    w["db"].add_all([models.Product(page_id=w["page_id"], product_name=f"P{i}", post_link="https://example.com/p",
                                    stock=1, review_status="pending") for i in range(limit)])
    w["db"].commit()
    over = c.post("/api/page/uploads", json=_body(w, "One too many"), headers=w["pg"])
    assert over.status_code == 409 and f"up to {limit} products" in over.json()["message"]


def test_editing_a_variant_renames_it_from_its_values(world):
    w, c = world, world["c"]
    size = _attr(w, f"Size {w['tag']}")
    r = c.post("/api/page/uploads", json=_body(w, "Basmati", [{"attrs": {size: "1kg"}, "price": 90, "stock": 3}]), headers=w["pg"])
    pid = r.json()["data"]["items"][0]["id"]
    e = c.patch(f"/api/page/uploads/{pid}", json=_body(w, "ignored", variant_attrs={size: "2kg"}, price=180), headers=w["pg"])
    assert e.status_code == 200, e.text
    assert e.json()["data"]["product_name"] == "Basmati (2kg)" and e.json()["data"]["base_name"] == "Basmati"


def _upload_csv(w, monkeypatch, text, expect=200):
    """POST a CSV, run the queued import job inline, return (response, products of the page by name)."""
    import asyncio
    from app.modules.catalog.services import csv_import_worker
    queued = []

    class _Pool:
        async def enqueue_job(self, name, *args):
            queued.append(args)

    async def _pool():
        return _Pool()

    monkeypatch.setattr("app.integrations.arq_queue.get_arq_pool", _pool)
    r = w["c"].post("/api/page/uploads/csv", headers=w["pg"], files={"file": ("p.csv", text.encode(), "text/csv")})
    assert r.status_code == expect, r.text
    if queued:
        async def _run():
            await csv_import_worker.import_csv_rows_task({}, *queued[0])
        asyncio.run(_run())
        w["db"].expire_all()
    rows = w["db"].query(models.Product).filter_by(page_id=w["page_id"]).all()
    return r, {p.product_name: p for p in rows}


def test_csv_template_has_only_the_column_names(world):
    w, c = world, world["c"]
    size, colour = _attr(w, f"Size {w['tag']}"), _attr(w, f"Colour {w['tag']}")
    r = c.get(f"/api/page/uploads/csv-template?attributes={size},{colour}", headers=w["pg"])
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    lines = r.text.splitlines()
    assert len(lines) == 1                                               # no demo rows to delete
    assert lines[0].split(",") == ["product_name", "post_link", "category", "description", size, colour,
                                   "price", "discount_price", "stock"]
    assert "products-template.csv" in r.headers["content-disposition"]
    assert c.get("/api/page/uploads/csv-template?attributes=nope", headers=w["pg"]).status_code == 400
    plain = c.get("/api/page/uploads/csv-template", headers=w["pg"]).text.splitlines()
    assert plain == ["product_name,post_link,category,description,price,discount_price,stock"]


def test_csv_rows_with_one_name_become_variants_of_one_product(world, monkeypatch):
    w = world
    size = _attr(w, f"Size {w['tag']}")
    csv_text = (f"product_name,post_link,category,price,stock,{size}\n"
                "Miniket Rice,https://example.com/p1,grocery,75,10,1kg\n"
                "Miniket Rice,https://example.com/p1,grocery,150,4,2kg\n"
                "Sugar,https://example.com/p2,grocery,120,9,\n")
    r, products = _upload_csv(w, monkeypatch, csv_text)
    assert r.json()["data"]["rejected_count"] == 0
    assert sorted(products) == ["Miniket Rice (1kg)", "Miniket Rice (2kg)", "Sugar"]
    rice = products["Miniket Rice (2kg)"]
    assert rice.base_name == "Miniket Rice" and rice.variant_attrs == {size: "2kg"} and float(rice.price) == 150
    assert products["Miniket Rice (1kg)"].group_key == rice.group_key
    # two product groups -> exactly the plan's two slots, one code each
    codes = {c.group_key: c.code for c in w["db"].query(models.ProductCode).filter_by(page_id=w["page_id"])}
    assert len(codes) == 2 and codes[rice.group_key] != codes[products["Sugar"].group_key]


def test_csv_variant_rules_are_reported_per_row(world, monkeypatch):
    w = world
    size = _attr(w, f"Size {w['tag']}")
    w["db"].query(models.PageAccount).filter_by(page_id=w["page_id"]).update({"product_slots_purchased": 5})
    w["db"].commit()
    csv_text = (f"product_name,post_link,stock,{size}\n"
                "Rice,https://example.com/p1,5,1kg\n"
                "Rice,https://example.com/p1,5,1kg\n"        # same values twice
                "Rice,https://example.com/p1,5,\n"            # variant row without a value
                "Oil,https://example.com/p2,5,\n"
                "Oil,https://example.com/p2,5,\n")            # plain name twice
    r, products = _upload_csv(w, monkeypatch, csv_text)
    data = r.json()["data"]
    assert sorted(products) == ["Oil", "Rice (1kg)"]
    reasons = {item["row"]: item["reasons"][0] for item in data["rejected_rows"]}
    assert reasons[3].startswith("Duplicate of row 2")
    assert "every row needs" in reasons[4]
    assert reasons[6].startswith("Duplicate of row 5")


def test_csv_over_30_variants_rejected_and_an_empty_extra_column_is_ignored(world, monkeypatch):
    w = world
    size = _attr(w, f"Size {w['tag']}")
    lines = [f"product_name,post_link,stock,{size},notes"]                         # "notes" stays empty: harmless
    lines += [f"Rice,https://example.com/p1,5,{i}kg," for i in range(32)]
    r, products = _upload_csv(w, monkeypatch, "\n".join(lines) + "\n")
    assert len(products) == 30 and r.json()["data"]["rejected_count"] == 2
    # a second upload may not push the product past 30 variants either
    r2, _ = _upload_csv(w, monkeypatch, f"product_name,post_link,stock,{size}\nRice,https://example.com/p1,5,99kg\n", expect=400)
    assert "at most 30" in r2.json()["message"]


def test_csv_with_an_attribute_the_system_does_not_have_is_refused_clearly(world, monkeypatch):
    w = world
    size = _attr(w, f"Size {w['tag']}")
    text = (f"product_name,post_link,stock,{size},weight\n"
            "Rice,https://example.com/p1,5,small,5kg\nRice,https://example.com/p1,5,large,25kg\n")
    r, products = _upload_csv(w, monkeypatch, text, expect=400)
    msg = r.json()["message"]
    assert "not an attribute in the system: weight" in msg and "Ask the super admin" in msg
    assert f"Size {w['tag']}" in msg                                               # what can be used instead
    assert products == {}                                                          # nothing was imported


def test_csv_with_a_switched_off_or_deleted_attribute_is_refused_clearly(world, monkeypatch):
    w, c = world, world["c"]
    colour = _attr(w, f"Colour {w['tag']}")
    aid = next(a["id"] for a in c.get("/api/admin/attributes", headers=w["sa"]).json()["data"]["items"] if a["key"] == colour)
    assert c.put(f"/api/admin/attributes/{aid}", json={"is_active": False}, headers=w["sa"]).status_code == 200
    text = f"product_name,post_link,stock,{colour}\nShirt,https://example.com/p1,5,Red\nShirt,https://example.com/p1,5,Blue\n"
    r, _ = _upload_csv(w, monkeypatch, text, expect=400)
    assert "switched off" in r.json()["message"]
    assert c.delete(f"/api/admin/attributes/{aid}", headers=w["sa"]).status_code == 200       # the super admin deletes it
    w["keys"].remove(colour)
    r, _ = _upload_csv(w, monkeypatch, text, expect=400)
    assert "not an attribute in the system" in r.json()["message"]


def test_csv_attribute_column_may_use_the_attribute_name(world, monkeypatch):
    w = world
    key = _attr(w, f"Pack Size {w['tag']}")                                       # key pack_size_<tag>
    header = f"Pack Size {w['tag']}"
    text = (f"product_name,post_link,stock,{header}\n"
            "Oil,https://example.com/p1,5,1L\nOil,https://example.com/p1,5,5L\n")
    r, products = _upload_csv(w, monkeypatch, text)
    assert sorted(products) == ["Oil (1L)", "Oil (5L)"]
    assert key.startswith("pack_size")


def _submit_all(w):
    ids = [str(p.id) for p in w["db"].query(models.Product).filter_by(page_id=w["page_id"])]
    r = w["c"].post("/api/page/uploads/bulk-submit", json={"upload_ids": ids}, headers=w["pg"])
    assert r.status_code == 200, r.text


def test_admin_reviews_a_products_variants_as_one_group(world, monkeypatch):
    w, c = world, world["c"]
    size = _attr(w, f"Size {w['tag']}")
    variants = [{"attrs": {size: "1kg"}, "price": 75, "stock": 10}, {"attrs": {size: "2kg"}, "price": 150, "stock": 4}]
    assert c.post("/api/page/uploads", json=_body(w, "Miniket Rice", variants), headers=w["pg"]).status_code == 200
    assert c.post("/api/page/uploads", json=_body(w, "Sugar"), headers=w["pg"]).status_code == 200
    _submit_all(w)

    groups = [g for g in c.get(f"/api/admin/product-uploads/pending-groups?limit=100&page_id={w['page_id']}", headers=w["sa"]).json()["data"]["items"]
              if g["page_id"] == str(w["page_id"])]
    by_name = {g["base_name"]: g for g in groups}
    assert set(by_name) == {"Miniket Rice", "Sugar"}
    rice = by_name["Miniket Rice"]
    assert rice["variant_count"] == 2 and rice["code"] == 101 and by_name["Sugar"]["code"] == 102
    assert [i["variant_attrs"] for i in rice["items"]] == [{size: "1kg"}, {size: "2kg"}]

    # reject the whole group at once; a reason is required
    ref = {"page_id": rice["page_id"], "group_key": rice["group_key"]}
    assert c.post("/api/admin/product-uploads/groups/reject", json=ref, headers=w["sa"]).status_code == 400
    r = c.post("/api/admin/product-uploads/groups/reject", json={**ref, "rejection_reason": "Wrong photo"}, headers=w["sa"])
    assert r.status_code == 200 and r.json()["data"]["rejected_count"] == 2
    w["db"].expire_all()
    rows = w["db"].query(models.Product).filter_by(page_id=w["page_id"]).all()
    assert {p.product_name: p.review_status for p in rows} == {
        "Miniket Rice (1kg)": "rejected", "Miniket Rice (2kg)": "rejected", "Sugar": "submitted"}
    # nothing left to review in that group
    assert c.post("/api/admin/product-uploads/groups/reject", json={**ref, "rejection_reason": "x"}, headers=w["sa"]).status_code == 404

    # approve the group (one job for all its variants); the single product is untouched
    queued = []

    class _Pool:
        async def enqueue_job(self, name, *args):
            queued.append((name, args))

    async def _pool():
        return _Pool()

    monkeypatch.setattr("app.modules.catalog.routers.admin_product_upload.get_arq_pool", _pool)
    sugar = by_name["Sugar"]
    r = c.post("/api/admin/product-uploads/groups/approve",
               json={"page_id": sugar["page_id"], "group_key": sugar["group_key"]}, headers=w["sa"])
    assert r.status_code == 200 and r.json()["data"]["approved_count"] == 1
    assert queued[0][0] == "enrich_bulk_task" and len(queued[0][1][0]) == 1
    w["db"].expire_all()
    assert w["db"].query(models.Product).filter_by(page_id=w["page_id"], product_name="Sugar").one().review_status == "processing"


def test_search_hits_collapse_to_one_line_per_product_with_code_and_options(world):
    from app.constants import ReviewStatus, SaleStatus
    from app.modules.bot.services.messenger.formatting import group_line
    from app.modules.catalog.services import variant_service
    w, c = world, world["c"]
    size = _attr(w, f"Size {w['tag']}")
    variants = [{"attrs": {size: "1kg"}, "price": 75, "stock": 10}, {"attrs": {size: "2kg"}, "price": 150, "stock": 0},
                {"attrs": {size: "5kg"}, "price": 370, "stock": 2}, {"attrs": {size: "9kg"}, "price": 900, "stock": 2}]
    assert c.post("/api/page/uploads", json=_body(w, "Miniket Rice", variants), headers=w["pg"]).status_code == 200
    assert c.post("/api/page/uploads", json=_body(w, "Sugar"), headers=w["pg"]).status_code == 200
    db = w["db"]
    rows = db.query(models.Product).filter_by(page_id=w["page_id"]).all()
    for r in rows:
        r.review_status = ReviewStatus.LIVE
    next(r for r in rows if r.product_name.endswith("(9kg)")).sale_status = SaleStatus.HOLD
    db.commit()

    def hit(r):
        return {"id": str(r.id), "product_name": r.product_name, "price": float(r.price), "discount_price": None,
                "stock": r.stock, "post_link": r.post_link}
    by = {r.product_name: r for r in rows}
    hits = [hit(by["Miniket Rice (2kg)"]), hit(by["Sugar"]), hit(by["Miniket Rice (1kg)"]), hit(by["Miniket Rice (5kg)"])]
    groups = variant_service.group_for_display(db, w["page_id"], hits)
    assert [g["product_name"] for g in groups] == ["Miniket Rice", "Sugar"]       # one entry per product
    rice = groups[0]
    assert rice["code"] == 101 and (rice["min_price"], rice["max_price"]) == (75, 370)
    assert [v["name"] for v in rice["variants"]] == ["Miniket Rice (1kg)", "Miniket Rice (2kg)", "Miniket Rice (5kg)"]  # held 9kg hidden
    assert group_line(rice) == "[P101] Miniket Rice - ৳75-370 (P1011 1kg, P1012 2kg · স্টক আউট, P1013 5kg)"
    assert group_line(groups[1]) == "[P102] Sugar (৳100)"


def test_code_command_parser():
    from app.modules.bot.services.ai.command_gate import parse_code_command, parse_remove_by_name
    assert parse_code_command("104") == (104, None, None)
    assert parse_code_command("#104 1kg") == (104, "1kg", None)
    assert parse_code_command("104 1kg 2") == (104, "1kg", 2)
    assert parse_code_command("104 5kg red 0") == (104, "5kg red", 0)
    assert parse_code_command("১০৪ ২") == (104, "2", None)                      # Bangla digits
    # the P prefix: P104, p104, P-104, P 104, P104 10, P104 1kg 2, Bangla digits
    assert parse_code_command("P104") == (104, None, None)
    assert parse_code_command("p104") == (104, None, None)
    assert parse_code_command("P-104") == (104, None, None)
    assert parse_code_command("P 104") == (104, None, None)
    assert parse_code_command("P111 10") == (111, "10", None)
    assert parse_code_command("P104 1kg 2") == (104, "1kg", 2)
    assert parse_code_command("P১০৪ ১০") == (104, "10", None)
    assert parse_code_command("[P104] 1kg 2") == (104, "1kg", 2)               # copied from a list, brackets and all
    assert parse_code_command("[P104]") == (104, None, None)
    for not_a_code in ("01712345678", "12", "12345678", "104 1kg\n2", "Rice (2)", "hello", "P12", "P12345678", "Pran 104", "P"):
        assert parse_code_command(not_a_code) is None, not_a_code
    assert parse_code_command("[P104] Miniket Rice (1kg) (2)") == (104, "Miniket Rice (1kg)", 2)   # a cart line
    assert parse_code_command("P104 Miniket Rice 1kg 2") == (104, "Miniket Rice 1kg", 2)
    assert parse_remove_by_name("remove rice") == "rice" and parse_remove_by_name("rice") is None


def test_name_command_parser():
    from app.modules.bot.services.ai.command_gate import parse_name_command
    assert parse_name_command("Miniket Rice 1kg 2") == ("Miniket Rice 1kg", 2)
    assert parse_name_command("Sugar ৩") == ("Sugar", 3)                         # Bangla digits
    assert parse_name_command("Miniket Rice (2)") == ("Miniket Rice", 2)           # a quantity in brackets
    assert parse_name_command("Miniket Rice (1kg) (2)") == ("Miniket Rice (1kg)", 2)   # copied from a cart line
    for not_one in ("Miniket Rice", "2", "100 200", "rice\n2", "01712345678", "Rice 1000"):
        assert parse_name_command(not_one) is None, not_one


def _live_world(w):
    from app.constants import ReviewStatus
    c = w["c"]
    size = _attr(w, f"Size {w['tag']}")
    variants = [{"attrs": {size: "1kg"}, "price": 75, "stock": 10}, {"attrs": {size: "2kg"}, "price": 150, "stock": 4}]
    assert c.post("/api/page/uploads", json=_body(w, "Miniket Rice", variants), headers=w["pg"]).status_code == 200
    assert c.post("/api/page/uploads", json=_body(w, "Sugar"), headers=w["pg"]).status_code == 200
    w["db"].query(models.Product).filter_by(page_id=w["page_id"]).update({"review_status": ReviewStatus.LIVE})
    w["db"].commit()
    session = models.ConversationSession(psid=f"ps{w['tag']}", page_id=w["page_id"],
                                         last_search_results=[{"id": "x", "product_name": "Miniket Rice"}])
    w["db"].add(session)
    w["db"].commit()
    w["session_id"] = session.id
    return session


def test_cart_by_code_asks_for_the_option_adds_updates_and_removes(world):
    from app.modules.bot.services.messenger import cart_codes
    from app.modules.bot.services.messenger.cart import _get_cart, _save_cart
    w = world
    session = _live_world(w)
    page = w["db"].get(models.Page, w["page_id"])

    def run(text):
        w["db"].refresh(session)
        return cart_codes.resolve(w["db"], page, session, text)

    # product with options and none given: the bot asks which, naming the product
    r = run("101")
    assert "Miniket Rice" in r.reply and "1) P1011 1kg" in r.reply and "2) P1012 2kg" in r.reply
    # the customer answers with the option number -> the normal `Name (qty)` line
    assert run("2").rewrite == "Miniket Rice (2kg) (1)"
    # a typed option value and a quantity in one message
    assert run("101 1kg 3").rewrite == "Miniket Rice (1kg) (3)"
    assert run("101 2").rewrite == "Miniket Rice (2kg) (1)"                      # option number
    # a plain product: a lone number is the quantity
    assert run("102 4").rewrite == "Sugar (4)"
    # an option that does not exist asks again instead of guessing
    assert "Miniket Rice" in run("101 9kg").reply
    # unknown code and a bare number without a list fall through to the normal flow
    assert run("999") is None
    session.last_search_results = None
    w["db"].commit()
    assert run("101") is None and run("101 1kg").rewrite == "Miniket Rice (1kg) (1)"

    # removal: qty 0 by code, and "remove <name>" when the name is unique in the cart
    rows = {p.product_name: p for p in w["db"].query(models.Product).filter_by(page_id=w["page_id"])}
    item = lambda n, q: {"id": str(rows[n].id), "product_name": n, "price": float(rows[n].price), "discount_price": None, "qty": q}
    _save_cart(w["db"], session, [item("Miniket Rice (1kg)", 3), item("Sugar", 2)], psid=session.psid, page_id=w["page_id"])
    w["db"].refresh(session)
    r = run("101 1kg 0")
    assert "Miniket Rice (1kg)" in r.reply and "Sugar" in r.reply and len(_get_cart(session)) == 1
    assert "Miniket Rice (1kg)" in run("101 1kg 0").reply and "নেই" in run("101 1kg 0").reply   # not in the cart any more
    assert run("remove oil") is None                                              # no such item in the cart
    r = run("remove sugar")
    assert "Sugar" in r.reply and "sugar" in r.reply and _get_cart(session) == []
    assert run("remove sugar") is None                                            # nothing left to match -> normal flow


def test_cart_by_name_works_like_the_code(world):
    from app.modules.bot.services.messenger import cart_codes
    w = world
    session = _live_world(w)
    page = w["db"].get(models.Page, w["page_id"])

    def run(text):
        w["db"].refresh(session)
        return cart_codes.resolve(w["db"], page, session, text)

    assert run("Miniket Rice 1kg 2").rewrite == "Miniket Rice (1kg) (2)"
    assert run("miniket  rice 2kg 1").rewrite == "Miniket Rice (2kg) (1)"           # case and spacing ignored
    assert run("Sugar 3").rewrite == "Sugar (3)"
    assert "Miniket Rice" in run("Miniket Rice 2").reply                           # which option? asked, not guessed
    assert run("[P101] 2kg 4").rewrite == "Miniket Rice (2kg) (4)"                 # the code copied with brackets
    for normal in ("Basmati Rice 1kg 2", "I want 2", "rice 1kg 2", "Miniket Rice", "Miniket Rice er dam koto"):
        assert run(normal) is None, normal                                         # not a product name: the AI decides


def test_cart_update_works_with_the_code_or_the_name(world):
    from app.modules.bot.services.messenger import cart_codes
    from app.modules.bot.services.messenger.cart import _get_cart, _save_cart
    w = world
    session = _live_world(w)
    page = w["db"].get(models.Page, w["page_id"])

    def run(text):
        w["db"].refresh(session)
        return cart_codes.resolve(w["db"], page, session, text)

    # a cart line copied back, code + name + (qty), and the code followed by the name
    assert run("[P101] Miniket Rice (1kg) (3)").rewrite == "Miniket Rice (1kg) (3)"
    assert run("P101 Miniket Rice 2kg 2").rewrite == "Miniket Rice (2kg) (2)"
    assert run("P102 Sugar 5").rewrite == "Sugar (5)"
    assert run("[P102] Sugar (5)").rewrite == "Sugar (5)"
    assert run("Miniket Rice (2kg) (4)").rewrite == "Miniket Rice (2kg) (4)"
    # with one option in the cart, the code or the name alone changes that one
    rows = {p.product_name: p for p in w["db"].query(models.Product).filter_by(page_id=w["page_id"])}
    item = lambda n, q: {"id": str(rows[n].id), "product_name": n, "price": float(rows[n].price), "discount_price": None, "qty": q}
    _save_cart(w["db"], session, [item("Miniket Rice (2kg)", 1), item("Sugar", 2)], psid=session.psid, page_id=w["page_id"])
    assert all(c.get("code") for c in _get_cart(session))                         # each line keeps its code
    from app.modules.bot.services.messenger.replies import _hint_after_cart_update
    first = _get_cart(session)[0]
    assert first["option"] == "" and first["code"] == 1012          # the option code names the option
    hint = _hint_after_cart_update(first)
    assert "P1012 (নতুন সংখ্যা)" in hint and "Miniket Rice (2kg) (নতুন সংখ্যা)" in hint
    assert run(f"P{first['code']} 2kg (4)").rewrite == "Miniket Rice (2kg) (4)"   # the example works as typed
    assert run("P101 3").rewrite == "Miniket Rice (2kg) (3)"
    assert run("Miniket Rice 5").rewrite == "Miniket Rice (2kg) (5)"
    assert run("Miniket Rice (6)").rewrite == "Miniket Rice (2kg) (6)"
    # remove by code, and qty 0 by name
    r = run("remove P102")
    assert "Sugar" in r.reply and [c["product_name"] for c in _get_cart(session)] == ["Miniket Rice (2kg)"]
    r = run("Miniket Rice 0")
    assert "Miniket Rice (2kg)" in r.reply and _get_cart(session) == []
    assert "নেই" in run("P101 0").reply                                          # nothing of it in the cart


def test_option_codes_name_one_option(world):
    from app.modules.bot.services.messenger import cart_codes
    from app.modules.bot.services.messenger.cart import _get_cart, _save_cart
    from app.modules.bot.services.messenger.replies import _hint_after_cart_update
    from app.modules.catalog.services import variant_service
    from app.modules.catalog.repositories import product_code_repo
    w = world
    session = _live_world(w)
    page = w["db"].get(models.Page, w["page_id"])
    rows = {p.product_name: p for p in w["db"].query(models.Product).filter_by(page_id=w["page_id"])}
    assert rows["Miniket Rice (1kg)"].option_no == 1 and rows["Miniket Rice (2kg)"].option_no == 2
    assert rows["Sugar"].option_no is None

    def run(text):
        w["db"].refresh(session)
        return cart_codes.resolve(w["db"], page, session, text)

    assert run("P1012 3").rewrite == "Miniket Rice (2kg) (3)"          # option code + quantity
    assert run("p1011").rewrite == "Miniket Rice (1kg) (1)"
    assert run("[P1012] Miniket Rice (2kg) (4)").rewrite == "Miniket Rice (2kg) (4)"
    assert run("P1019 2") is None                                        # no option 9: the normal flow
    assert "P1011 1kg" in run("P101").reply                              # the question lists the option codes
    # codes for orders, the cart and its hint
    assert variant_service.codes_for_products(w["db"], w["page_id"], [rows["Miniket Rice (2kg)"].id, rows["Sugar"].id]) == {
        str(rows["Miniket Rice (2kg)"].id): 1012, str(rows["Sugar"].id): 102}
    item = {"id": str(rows["Miniket Rice (2kg)"].id), "product_name": "Miniket Rice (2kg)", "price": 150.0, "discount_price": None, "qty": 1}
    _save_cart(w["db"], session, [item], psid=session.psid, page_id=w["page_id"])
    line = _get_cart(session)[0]
    assert line["code"] == 1012 and line["option"] == ""
    assert "P1012 (নতুন সংখ্যা)" in _hint_after_cart_update(line)
    r = run("remove P1012")
    assert "Miniket Rice (2kg)" in r.reply and _get_cart(session) == []
    # a new product code never starts with another code, so an option code can only mean one product
    for _ in range(12):
        product_code_repo.add(w["db"], w["page_id"], f"filler{_}{w['tag']}", product_code_repo.next_code(w["db"], w["page_id"]))
    taken = [str(c.code) for c in w["db"].query(models.ProductCode).filter_by(page_id=w["page_id"])]
    assert not any(a != b and b.startswith(a) for a in taken for b in taken), taken


def test_product_lists_carry_the_code_and_variant_values(world):
    from app.core.list_query import ListParams
    from app.modules.admin.services import manager_view_service
    w, c = world, world["c"]
    session = _live_world(w)
    listed = c.get("/api/page/products", headers=w["pg"]).json()["data"]
    rows = listed["items"] if isinstance(listed, dict) else listed
    by_name = {r["product_name"]: r for r in rows}
    assert {r["code"] for r in rows if r["base_name"] == "Miniket Rice"} == {101} and by_name["Sugar"]["code"] == 102
    assert by_name["Miniket Rice (2kg)"]["variant_attrs"] and by_name["Sugar"]["variant_attrs"] in ({}, None)
    seen = manager_view_service.products(w["db"], w["page_id"], ListParams(offset=0, limit=50))[0]
    one = next(i for i in seen if i["name"] == "Miniket Rice (1kg)")
    assert one["code"] == 101 and one["base_name"] == "Miniket Rice" and one["variant_attrs"]


def test_a_list_of_products_tells_the_customer_to_type_the_code(world, monkeypatch):
    """The reply for 2+ products (one line per product, then how to order) must not crash."""
    import asyncio
    from app.modules.bot.services.ai import executor
    from app.modules.bot.services.ai.decision import Decision
    w = world
    session = _live_world(w)
    page = w["db"].get(models.Page, w["page_id"])
    rows = {r.product_name: r for r in w["db"].query(models.Product).filter_by(page_id=w["page_id"])}
    products = {str(r.id): {"id": str(r.id), "product_name": r.product_name, "category": r.category, "price": float(r.price),
                            "discount_price": None, "stock": r.stock, "post_link": r.post_link} for r in rows.values()}
    sent = []

    async def fake(psid, text, page_id, token):
        sent.append(text)
    monkeypatch.setattr(executor, "send_text_message", fake)
    ids = [str(rows["Miniket Rice (1kg)"].id), str(rows["Sugar"].id)]
    asyncio.run(executor.execute(db=w["db"], page=page, session_row=session, psid=session.psid, page_id="m",
                                 access_token="t", decision=Decision(action="show_products", products=ids, label="shopping"),
                                 products=products, text="rice", is_new_session=False))
    reply = sent[-1]
    assert "[P101] Miniket Rice" in reply and "[P102] Sugar" in reply    # one line per product, the code set apart
    assert "P101 1kg 2" in reply and "Miniket Rice 1kg 2" in reply       # the hint shows both ways: code or name


def test_choose_hint_without_a_code_falls_back_to_the_name():
    from app.modules.bot.services.ai import executor
    hint = executor._choose_hint({"code": None, "product_name": "Honey 500g", "variants": []})
    assert "Honey 500g" in hint


def test_page_counts_show_products_not_variant_rows(world):
    from app.modules.catalog.services import product_service
    w, c = world, world["c"]
    size = _attr(w, f"Size {w['tag']}")
    r = c.post("/api/page/uploads", json=_body(w, "Miniket Rice", [{"attrs": {size: v}, "price": 75, "stock": 1}
                                                                   for v in ("1kg", "5kg", "10kg")]), headers=w["pg"])
    assert r.status_code == 200, r.text
    assert c.post("/api/page/uploads", json=_body(w, "Sugar"), headers=w["pg"]).status_code == 200
    w["db"].query(models.Product).filter_by(page_id=w["page_id"], product_name="Miniket Rice (1kg)").update(
        {"review_status": "live"})
    w["db"].commit()
    assert product_service.count_product_groups(w["db"], w["page_id"]) == 2
    assert product_service.count_product_groups(w["db"], w["page_id"], live_only=True) == 1
    breakdown = product_service.status_breakdown(w["db"], w["page_id"])
    assert breakdown["total"] == 2 and breakdown["pending"] == 2 and breakdown["live"] == 1
    details = c.get(f"/api/admin/pages/{w['page_id']}", headers=w["sa"])
    assert details.status_code == 200, details.text
    assert details.json()["data"]["catalog"]["products_count"] == 2


def test_shop_orders_show_each_items_product_code(world):
    from decimal import Decimal
    w, c = world, world["c"]
    _live_world(w)
    rice = w["db"].query(models.Product).filter_by(page_id=w["page_id"], product_name="Miniket Rice (2kg)").one()
    g = models.OrderGroup(page_id=w["page_id"], psid="p1", order_code=f"N{w['tag'][:6]}", customer_name="Rahima",
                          customer_phone="01711111111", subtotal=Decimal("300"), delivery_charge=Decimal("60"),
                          total_price=Decimal("360"), payment_method="cod")
    w["db"].add(g)
    w["db"].flush()
    o = models.Order(page_id=w["page_id"], group_id=g.id, section="normal", total_price=Decimal("300"))
    w["db"].add(o)
    w["db"].flush()
    w["db"].add_all([models.OrderItem(order_id=o.id, product_id=rice.id, product_name=rice.product_name, price=150, quantity=2),
                     models.OrderItem(order_id=o.id, product_id=None, product_name="Deleted product", price=10, quantity=1)])
    w["db"].commit()
    try:
        groups = c.get("/api/page/orders", headers=w["pg"]).json()["data"]["items"]
        items = {i["product_name"]: i for i in groups[0]["sections"][0]["items"]}
        assert items["Miniket Rice (2kg)"]["code"] == 1012 and items["Miniket Rice (2kg)"]["product_id"] == str(rice.id)
        assert items["Deleted product"]["code"] is None and items["Deleted product"]["product_id"] is None
    finally:
        w["db"].query(models.OrderItem).filter_by(order_id=o.id).delete()
        w["db"].query(models.Order).filter_by(id=o.id).delete()
        w["db"].query(models.OrderGroup).filter_by(id=g.id).delete()
        w["db"].commit()


def test_shop_dashboard_summarises_every_panel(world):
    w, c = world, world["c"]
    _live_world(w)
    db = w["db"]
    rows = {p.product_name: p for p in db.query(models.Product).filter_by(page_id=w["page_id"])}
    rows["Miniket Rice (2kg)"].sale_status = "hold"                 # one option on hold: the product still sells
    rows["Sugar"].stock = 0                                         # out of stock
    db.add(models.Product(page_id=w["page_id"], product_name="Bad Oil", base_name="Bad Oil", group_key="bad oil",
                          post_link="https://x", price=10, stock=1, review_status="rejected", rejection_reason="Blurry photo"))
    db.commit()
    data = c.get("/api/page/dashboard", headers=w["pg"]).json()["data"]
    p = data["products"]
    assert (p["total"], p["live"], p["on_hold"], p["out_of_stock"], p["rejected"]) == (3, 2, 1, 1, 1), p
    assert p["rejected_reasons"] == [{"reason": "Blurry photo", "count": 1}]
    o = data["orders"]
    assert set(o) >= {"to_review", "payment_to_fix", "preorder", "approved", "cancelled", "total", "sheet_connected"}
    m = data["messages"]
    assert set(m) >= {"conversations", "need_reply", "in_queue", "slow", "stop", "waiting"}
    assert "notifications_unread" not in data          # notifications show in the strip and the sidebar
