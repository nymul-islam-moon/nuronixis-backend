"""Orders → Google Sheets: cancel, approve with stock, the daily export, fetch back, the scheduler.

Google is replaced by an in-memory spreadsheet. Runs against the local test database (DATABASE_URL);
skipped when there is none."""
import json
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    with SessionLocal() as _db:
        _db.execute(models.GoogleSheetLink.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False

pytestmark = pytest.mark.skipif(not DB_OK, reason="needs the local test database")


class FakeGoogle:
    """Spreadsheets as {id: {tab: [rows]}} (row 0 = header); tab ids are positions."""

    def __init__(self):
        self.sheets: dict = {}
        self.calls = 0
        self.fail = False
        self.styled: dict = {}             # sheet id → tab ids that got alternating colors
        self.style_requests = 0

    def _tabs(self, sid):
        return self.sheets.setdefault(sid, {})

    def tab_ids(self, token, sid):
        self.calls += 1
        if self.fail:
            from app.integrations.google_sheets import GoogleError
            raise GoogleError("Google Sheets error 403: The caller does not have permission", 403, revoked=True)
        tabs = self._tabs(sid)
        return {t: i for i, t in enumerate(tabs)}

    def sheet_info(self, token, sid):
        ids = self.tab_ids(token, sid)
        done = self.styled.get(sid, set())
        return {t: {"id": i, "styled": i in done} for t, i in ids.items()}

    def batch_get(self, token, sid, ranges):
        self.calls += 1
        out = []
        for r in ranges:
            tab, cols = r.split("!")
            rows = self._tabs(sid).get(tab, [])[(0 if cols.startswith("A1") else 1):]
            width = 2 if cols.endswith(":B") else 99
            out.append([[("" if v is None else str(v)) for v in row[:width]] for row in rows])
        return out

    def batch_update(self, token, sid, requests):
        self.calls += 1
        tabs = self._tabs(sid)
        names = list(tabs)
        for req in requests:
            if "addSheet" in req:
                tabs[req["addSheet"]["properties"]["title"]] = []
                names = list(tabs)
            elif "deleteDimension" in req:
                rng = req["deleteDimension"]["range"]
                if rng["dimension"] == "ROWS":
                    del tabs[names[rng["sheetId"]]][rng["startIndex"]:rng["endIndex"]]    # the whole range, like Google
                else:
                    for row in tabs[names[rng["sheetId"]]]:
                        del row[rng["startIndex"]:rng["endIndex"]]
            elif "updateCells" in req:
                u = req["updateCells"]
                if "range" in u:                                   # clear the tab
                    tabs[names[u["range"]["sheetId"]]][:] = []
                else:
                    tab = tabs[names[u["start"]["sheetId"]]]
                    i = u["start"]["rowIndex"]
                    while len(tab) <= i:
                        tab.append([])
                    tab[i] = [next(iter(c["userEnteredValue"].values())) for c in u["rows"][0]["values"]]
            elif "addBanding" in req:
                self.style_requests += 1
                self.styled.setdefault(sid, set()).add(req["addBanding"]["bandedRange"]["range"]["sheetId"])
            elif "appendCells" in req:
                tab = names[req["appendCells"]["sheetId"]]
                for row in req["appendCells"]["rows"]:
                    tabs[tab].append([next(iter(c["userEnteredValue"].values())) for c in row["values"]])
        return {}

    def append_values(self, token, sid, tab, rows):
        self.calls += 1
        self._tabs(sid).setdefault(tab, [["header"]]).extend(rows)
        return {}

    def add_sheet(self, sid, tabs, header):
        self.sheets[sid] = {t: [list(header)] for t in tabs}


@pytest.fixture()
def world(monkeypatch):
    from app.integrations import google_sheets as gs
    from app.modules.sheets.services import sheet_layout as L
    fake = FakeGoogle()
    for name in ("tab_ids", "sheet_info", "batch_get", "batch_update", "append_values"):
        monkeypatch.setattr(gs, name, getattr(fake, name))
    monkeypatch.setattr(gs, "access_token", lambda rt: "token")

    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    page = models.Page(page_username=f"os{tag}", page_name=f"Shop {tag}", page_password_hash=auth.hash_password("pw12345678"))
    db.add(page)
    db.commit()
    rice = models.Product(page_id=page.id, product_name="Rice 1kg", base_name="Rice 1kg", group_key=f"rice-{tag}",
                          price=Decimal("100"), stock=10, review_status="live")
    db.add(rice)
    db.commit()
    sid = f"sheet-{tag}"
    fake.add_sheet(sid, L.PAGE_TABS, L.PAGE_HEADER)
    link = models.GoogleSheetLink(page_id=page.id, refresh_token="rt", spreadsheet_id=sid, spreadsheet_url="https://x/s")
    db.add(link)
    db.commit()
    tok = auth.create_access_token({"page_id": str(page.id), "type": "page", "session_epoch": page.session_epoch or 0})
    ctx = dict(db=db, tag=tag, page=page, rice=rice, sid=sid, fake=fake, link=link, c=TestClient(main.app),
               pg={"Authorization": "Bearer " + tok})
    yield ctx
    db.rollback()
    db.query(models.OrderGroup).filter_by(page_id=page.id).delete()
    db.query(models.GoogleSheetLink).filter_by(page_id=page.id).delete()
    db.query(models.AdminNotification).filter(models.AdminNotification.page_id == page.id).delete()
    db.query(models.Product).filter_by(page_id=page.id).delete()
    db.query(models.Page).filter_by(id=page.id).delete()
    db.commit()
    db.close()


def _order(w, status="awaiting_admin_review", qty=2, held=True, section="normal", created=None, code=None):
    """An order as the bot makes it: a normal order reserves its stock at checkout."""
    db, rice = w["db"], w["rice"]
    if held and status != "preorder":
        rice.stock -= qty
    g = models.OrderGroup(page_id=w["page"].id, psid=f"p-{uuid.uuid4().hex[:6]}",
                          order_code=code or str(uuid.uuid4().int)[:11], customer_name="Rahima",
                          customer_phone="01711111111", district="Dhaka", street_address="Road 1",
                          subtotal=Decimal(100 * qty), delivery_charge=Decimal("60"),
                          total_price=Decimal(100 * qty + 60), payment_method="bkash",
                          created_at=created or datetime.utcnow())
    db.add(g)
    db.flush()
    o = models.Order(page_id=w["page"].id, group_id=g.id, section=section, status=status,
                     total_price=Decimal(100 * qty), stock_held=held and status != "preorder")
    db.add(o)
    db.flush()
    db.add(models.OrderItem(order_id=o.id, product_id=rice.id, product_name="Rice 1kg", price=100, quantity=qty))
    db.commit()
    return g, o


def _stock(w):
    w["db"].expire_all()
    return w["db"].get(models.Product, w["rice"].id).stock


def _tab(w, name):
    return w["fake"].sheets[w["sid"]][name][1:]


def _export(w, now=None, **opts):
    from app.modules.customers.services import order_sheet_export
    w["db"].expire_all()
    return order_sheet_export.run(w["db"], opts, now=now, only_pages=[w["page"].id])


def _groups(w):
    w["db"].expire_all()
    return w["db"].query(models.OrderGroup).filter_by(page_id=w["page"].id).all()


# ── Owner actions ──────────────────────────────────────────────────────────────────

def test_cancel_gives_the_stock_back_and_keeps_the_order(world):
    w = world
    _g, o = _order(w, qty=3)
    assert _stock(w) == 7
    r = w["c"].post(f"/api/page/orders/{o.id}/cancel", headers=w["pg"])
    assert r.status_code == 200, r.text
    assert _stock(w) == 10
    assert [s.status for g in _groups(w) for s in g.sections] == ["cancelled"]
    assert w["c"].post(f"/api/page/orders/{o.id}/cancel", headers=w["pg"]).status_code == 404     # only once
    assert w["c"].delete(f"/api/page/orders/{o.id}", headers=w["pg"]).status_code in (404, 405)   # no Delete any more


def test_approving_an_order_without_held_stock_takes_it_or_refuses(world):
    w = world
    _g, pre = _order(w, status="preorder", qty=4, section="preorder")
    assert _stock(w) == 10
    assert w["c"].post(f"/api/page/orders/{pre.id}/approve", headers=w["pg"]).status_code == 200
    assert _stock(w) == 6                                                    # taken at approval
    _g2, big = _order(w, qty=50, held=False)                                 # like a fetched order
    r = w["c"].post(f"/api/page/orders/{big.id}/approve", headers=w["pg"])
    assert r.status_code == 409 and "Not enough stock" in r.json()["message"]
    assert _stock(w) == 6
    _g3, held = _order(w, qty=2)                                              # a normal order: stock already taken
    assert _stock(w) == 4
    assert w["c"].post(f"/api/page/orders/{held.id}/approve", headers=w["pg"]).status_code == 200
    assert _stock(w) == 4


# ── Daily export ─────────────────────────────────────────────────────────────────

def test_export_moves_every_order_to_its_tab_and_cleans_the_system(world):
    w = world
    _order(w, status="confirmed", qty=1, code="11111111111")
    _order(w, qty=2, code="22222222222")                                      # unconfirmed, holds 2
    _order(w, status="preorder", qty=5, section="preorder", code="33333333333")
    _order(w, status="cancelled", qty=1, held=False, code="44444444444")
    assert _stock(w) == 7
    s = _export(w)
    assert s["orders_saved"] == 4 and s["rows_written"] == 4 and _groups(w) == []
    assert _stock(w) == 9                                                     # the unconfirmed order's stock went back
    assert [r[0] for r in _tab(w, "Confirmed")] == ["11111111111"]
    assert [r[0] for r in _tab(w, "Unconfirmed")] == ["22222222222"]
    assert [r[0] for r in _tab(w, "Preorders")] == ["33333333333"]
    assert [r[0] for r in _tab(w, "Cancelled")] == ["44444444444"]
    row = _tab(w, "Unconfirmed")[0]
    assert row[2] == "Waiting for approval" and "Rice 1kg × 2" in row[7] and row[10] == 200.0
    assert json.loads(row[-1])["group"]["customer_name"] == "Rahima"


def test_without_a_sheet_orders_stay_until_they_are_too_old(world):
    w = world
    w["db"].delete(w["link"])
    w["db"].commit()
    _order(w, qty=1, created=datetime.utcnow() - timedelta(days=3))
    _order(w, qty=1)
    s = _export(w, keep_unconnected_days=2)
    assert s["orders_deleted_unsaved"] == 1 and s["orders_kept"] == 1 and len(_groups(w)) == 1


def test_a_failing_sheet_keeps_the_orders_and_tells_the_owner(world):
    w = world
    _order(w, qty=1)
    w["fake"].fail = True
    s = _export(w)
    assert s["failed_pages"] == [str(w["page"].id)] and len(_groups(w)) == 1
    w["db"].expire_all()
    assert "permission" in w["db"].get(models.GoogleSheetLink, w["link"].id).last_error
    kinds = [n.kind for n in w["db"].query(models.AdminNotification).filter_by(page_id=w["page"].id)]
    assert "order_sheet_failed" in kinds


def test_customers_sheet_has_one_row_per_phone(world):
    from app.modules.sheets.services import sheet_layout as L
    w = world
    admin = w["db"].query(models.GoogleSheetLink).filter_by(is_admin=True).first()
    made = admin is None
    if made:
        admin = models.GoogleSheetLink(is_admin=True, refresh_token="rt", spreadsheet_id="admin-sheet")
        w["db"].add(admin)
        w["db"].commit()
    sid = admin.spreadsheet_id
    try:
        # An older sheet layout (Date ... Order code, Customer ID) with the same customer twice.
        w["fake"].sheets[sid] = {"Customers": [
            ["Date", "Page", "Customer", "Phone", "Address", "Order code", "Customer ID"],
            ["01 Nov", "Old Shop", "Rahim", "01800000000", "Old road", "111", "psid-a"],
            ["02 Nov", "Old Shop", "Rahim Uddin", "+8801800000000", "New road", "222", "psid-a"]]}
        g1, _ = _order(w, qty=1)                                     # Rahima 01711111111
        _export(w)
        rows = w["fake"].sheets[sid]["Customers"]
        assert rows[0] == L.ADMIN_HEADER
        assert sorted(r[3] for r in rows[1:]) == ["+8801800000000", "01711111111"]          # one row per phone
        assert next(r for r in rows[1:] if r[3].endswith("1800000000"))[2] == "Rahim Uddin"   # the newer one kept
        assert all(len(r) == 5 for r in rows)                        # Order code and Customer ID are gone

        # The same customer orders again with a new name and address: their row is updated, not added.
        g2, _ = _order(w, qty=1)
        w["db"].query(models.OrderGroup).filter_by(id=g2.id).update(
            {"customer_name": "Rahima Khatun", "street_address": "Lake Road 9", "customer_phone": "+880 1711-111111"})
        w["db"].commit()
        _export(w)
        rows = w["fake"].sheets[sid]["Customers"][1:]
        mine = [r for r in rows if r[3] == "01711111111"]
        assert len(mine) == 1 and mine[0][2] == "Rahima Khatun" and "Lake Road 9" in mine[0][4]

        # Erasing a customer's data in the system never touches the Customers sheet (a separate record).
        from app.modules.customers.services import customer_erasure
        customer_erasure.erase_customer(w["db"], w["page"], g2.psid)
        assert any(r[3] == "01711111111" for r in w["fake"].sheets[sid]["Customers"][1:])
    finally:
        if made:
            w["db"].query(models.GoogleSheetLink).filter_by(id=admin.id).delete()
            w["db"].commit()


# ── Fetch back ───────────────────────────────────────────────────────────────────

def test_fetch_brings_orders_back_and_the_next_export_replaces_their_rows(world):
    w = world
    _order(w, qty=2, code="55555555555")
    _order(w, status="preorder", qty=3, section="preorder", code="66666666666")
    _order(w, status="confirmed", qty=1, code="77777777777")
    _export(w)
    assert _stock(w) == 9

    r = w["c"].post("/api/page/orders/sync-sheet", headers=w["pg"])
    assert r.status_code == 200 and r.json()["data"]["orders"] == 2, r.text
    assert _tab(w, "Unconfirmed") == [] and _tab(w, "Preorders") == [] and len(_tab(w, "Confirmed")) == 1
    groups = {g.order_code: g for g in _groups(w)}
    assert set(groups) == {"55555555555", "66666666666"}
    assert all(g.from_sheet_at and not s.stock_held for g in groups.values() for s in g.sections)
    again = w["c"].post("/api/page/orders/sync-sheet", headers=w["pg"])          # nothing left
    assert again.status_code == 200 and again.json()["data"]["orders"] == 0

    # The export right after the fetch leaves them (hold time); approving takes the stock now.
    assert _export(w)["orders_kept"] == 2 and len(_groups(w)) == 2
    sec = groups["55555555555"].sections[0]
    approved = w["c"].post(f"/api/page/orders/{sec.id}/approve", headers=w["pg"])
    assert approved.status_code == 200
    assert _stock(w) == 7

    # Sync right after approving: the confirmed order goes to the sheet and leaves the system at once
    # (no hold time), the still-pending preorder stays.
    w["c"].post("/api/page/orders/sync-sheet", headers=w["pg"])
    assert [g.order_code for g in _groups(w)] == ["66666666666"]
    assert "55555555555" in [r[0] for r in _tab(w, "Confirmed")]
    assert not _groups(w)[0].sections[0].stock_held
    assert approved.json()["data"]["notified"] is False                    # a fetched order sends the customer nothing

    # A day later the preorder goes back too: no duplicate rows anywhere.
    _export(w, now=datetime.utcnow() + timedelta(hours=25))
    assert _groups(w) == []
    assert sorted(r[0] for r in _tab(w, "Confirmed")) == ["55555555555", "77777777777"]
    assert [r[0] for r in _tab(w, "Preorders")] == ["66666666666"] and _tab(w, "Unconfirmed") == []


# ── Scheduler ────────────────────────────────────────────────────────────────────

def test_scheduler_time_settings_and_scheduled_run(world, monkeypatch):
    from app.modules.ops.services import scheduler_service as svc
    db = world["db"]
    row = svc._row(db, svc.ORDER_EXPORT)
    saved = (row.daily_time, dict(row.options or {}), row.next_run_at)
    try:
        noon = datetime(2026, 11, 18, 5, 0)                     # 11:00 in Bangladesh
        assert svc.next_run_after("00:00", noon) == datetime(2026, 11, 18, 18, 0)      # 12 AM next night
        assert svc.next_run_after("12:30", noon) == datetime(2026, 11, 18, 6, 30)      # later today
        with pytest.raises(Exception):
            svc.update(db, svc.ORDER_EXPORT, "25:00", None)
        with pytest.raises(Exception):
            svc.update(db, svc.ORDER_EXPORT, None, {"keep_unconnected_days": 99})
        out = svc.update(db, svc.ORDER_EXPORT, "01:15", {"keep_unconnected_days": 3})
        assert out["daily_time"] == "01:15" and svc.options(db, svc.ORDER_EXPORT)["keep_unconnected_days"] == 3

        ran = []
        monkeypatch.setitem(svc.JOBS[svc.ORDER_EXPORT], "run", lambda d, o: ran.append(o) or {"orders_saved": 0})
        row = svc._row(db, svc.ORDER_EXPORT)
        row.next_run_at = datetime.utcnow() - timedelta(minutes=1)
        db.commit()
        out = svc.run(db, svc.ORDER_EXPORT, True)                 # started by its queue job at the exact time
        assert out["status"] == "ok" and len(ran) == 1
        db.expire_all()
        row = svc._row(db, svc.ORDER_EXPORT)
        assert row.last_status == "ok" and row.next_run_at > datetime.utcnow() and row.running_since is None
    finally:
        row = svc._row(db, svc.ORDER_EXPORT)
        row.daily_time, row.options, row.next_run_at = saved
        row.running_since = None
        db.commit()


# ── Connecting Google ──────────────────────────────────────────────────────────────

def test_connect_creates_the_page_sheet_and_status_shows_it(world, monkeypatch):
    from app.core.settings import settings
    from app.integrations import google_sheets as gs
    w = world
    w["db"].delete(w["link"])
    w["db"].commit()
    for k, v in (("GOOGLE_OAUTH_CLIENT_ID", "cid"), ("GOOGLE_OAUTH_CLIENT_SECRET", "sec"),
                 ("GOOGLE_OAUTH_REDIRECT_URI", "https://api.test/api/google/oauth/callback")):
        monkeypatch.setattr(settings, k, v)
    made = {}
    monkeypatch.setattr(gs, "exchange_code", lambda code: {"refresh_token": "rt-new", "access_token": "at", "email": "o@x.com"})
    monkeypatch.setattr(gs, "create_spreadsheet", lambda tok, title, tabs: made.update(title=title, tabs=[t for t, _ in tabs])
                        or {"id": "new-sheet", "url": "https://docs.google.com/new", "tabs": {t: i for i, (t, _) in enumerate(tabs)}})

    url = w["c"].get("/api/page/google/connect", headers=w["pg"]).json()["data"]["url"]
    assert "drive.file" in url and "access_type=offline" in url
    state = url.split("state=")[1].split("&")[0]
    r = w["c"].get(f"/api/google/oauth/callback?code=abc&state={state}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].endswith("/shop/orders?google=connected")
    assert made == {"title": f"Shop_{w['tag']}_order_records", "tabs": ["Confirmed", "Unconfirmed", "Preorders", "Cancelled"]}
    # the state works once
    again = w["c"].get(f"/api/google/oauth/callback?code=abc&state={state}", follow_redirects=False)
    assert "google=error" in again.headers["location"]

    d = w["c"].get("/api/page/google", headers=w["pg"]).json()["data"]
    assert d["connected"] and d["sheet_url"] == "https://docs.google.com/new" and d["email"] == "o@x.com"
    assert d["keep_unconnected_days"] >= 1 and len(d["export_time"]) == 5 and "next_fetch_at" not in d
    assert "refresh_token" not in json.dumps(d)

    monkeypatch.setattr(gs, "revoke", lambda rt: None)
    assert w["c"].delete("/api/page/google", headers=w["pg"]).status_code == 200
    assert w["c"].post("/api/page/orders/sync-sheet", headers=w["pg"]).status_code == 400


def test_tabs_get_their_colors_once(world):
    from app.modules.sheets.services import sheet_layout as L
    w = world
    _order(w, qty=1)
    _export(w)
    assert w["fake"].style_requests == 4                      # Confirmed, Unconfirmed, Preorders, Cancelled
    _order(w, qty=1)
    _export(w)
    assert w["fake"].style_requests == 4                      # already styled: not again
    reqs = L.style_requests(L.CONFIRMED, 7)
    header = next(r for r in reqs if "repeatCell" in r)["repeatCell"]["cell"]["userEnteredFormat"]
    assert header["textFormat"]["bold"] and header["backgroundColor"]["green"] > 0.5      # green header
    assert any("updateDimensionProperties" in r and r["updateDimensionProperties"]["properties"].get("hiddenByUser")
               for r in reqs)                                  # data column stays hidden
    assert not any("hiddenByUser" in str(r) for r in L.style_requests(L.CUSTOMERS, 1))


def test_fetched_preorder_takes_stock_and_removed_products_are_named(world):
    w = world
    _order(w, status="preorder", qty=4, section="preorder", code="81111111111")
    gone = models.Product(page_id=w["page"].id, product_name="Old Soap", base_name="Old Soap",
                          group_key=f"soap-{w['tag']}", price=Decimal("50"), stock=5, review_status="live")
    w["db"].add(gone)
    w["db"].commit()
    g, o = _order(w, qty=1, code="82222222222")
    w["db"].query(models.OrderItem).filter_by(order_id=o.id).update({"product_id": gone.id, "product_name": "Old Soap"})
    w["db"].commit()
    _export(w)
    w["db"].query(models.Product).filter_by(id=gone.id).delete()          # the product is removed later
    w["db"].commit()

    r = w["c"].post("/api/page/orders/sync-sheet", headers=w["pg"]).json()
    assert r["data"]["orders"] == 2 and r["data"]["removed_products"] == ["Old Soap"]
    assert "Old Soap" in r["message"] and "only be cancelled" in r["message"]
    groups = {x.order_code: x for x in _groups(w)}
    stock_before = _stock(w)
    pre = groups["81111111111"].sections[0]
    assert w["c"].post(f"/api/page/orders/{pre.id}/approve", headers=w["pg"]).status_code == 200
    assert _stock(w) == stock_before - 4                                 # a fetched preorder takes its stock
    soap = groups["82222222222"].sections[0]
    bad = w["c"].post(f"/api/page/orders/{soap.id}/approve", headers=w["pg"])
    assert bad.status_code == 409 and "no longer exists" in bad.json()["message"]
    assert w["c"].post(f"/api/page/orders/{soap.id}/cancel", headers=w["pg"]).status_code == 200


def test_sync_skips_incomplete_rows_and_confirmed_can_be_cleared(world):
    w = world
    _order(w, qty=1, code="91111111111")
    _order(w, status="confirmed", qty=1, code="92222222222")
    _order(w, status="confirmed", qty=1, code="93333333333")
    _export(w)
    w["fake"].sheets[w["sid"]]["Unconfirmed"].append(["99999999999", "Ready to ship", "edited by hand"])   # no data
    r = w["c"].post("/api/page/orders/sync-sheet", headers=w["pg"]).json()
    assert r["data"]["orders"] == 1 and r["data"]["skipped_rows"] == 1 and "1 incomplete row was skipped" in r["message"]
    assert len(_tab(w, "Confirmed")) == 2                                # Sync leaves Confirmed alone
    for _ in range(2):                                                   # clearing is separate and has no limit
        assert w["c"].post("/api/page/google/clear-confirmed", headers=w["pg"]).status_code == 200
    assert _tab(w, "Confirmed") == [] and w["fake"].sheets[w["sid"]]["Confirmed"][0][0] == "Order code"


def test_sync_sends_only_confirmed_orders_to_the_sheet_and_leaves_the_rest_alone(world):
    w = world
    _order(w, qty=1, code="95555555555")                                      # pending: stays in the system
    _order(w, status="confirmed", qty=1, code="96666666666")
    _order(w, status="cancelled", qty=1, code="97777777777")
    r = w["c"].post("/api/page/orders/sync-sheet", headers=w["pg"]).json()
    assert r["data"]["orders_sent"] == 1 and "1 confirmed order saved" in r["message"]
    assert [x[0] for x in _tab(w, "Confirmed")] == ["96666666666"] and _tab(w, "Cancelled") == []
    assert _tab(w, "Unconfirmed") == []                                       # the pending order was not sent
    assert sorted(g.order_code for g in _groups(w)) == ["95555555555", "97777777777"]     # pending + cancelled stay
    assert all(g.from_sheet_at is None for g in _groups(w))
    saved = {g.order_code: g.customer_saved_at for g in _groups(w)}            # only the confirmed order's customer was saved
    assert saved["95555555555"] is None and saved["97777777777"] is None


def test_each_page_has_a_daily_sync_limit_and_a_failed_sync_does_not_count(world, monkeypatch):
    from app.modules.customers.services import order_sheet_fetch as osf
    w = world
    _order(w, qty=1, code="94444444444")
    _export(w)
    limit = w["c"].get("/api/page/google", headers=w["pg"]).json()["data"]["syncs_per_day"]
    assert limit == 3
    real = osf.fetch
    monkeypatch.setattr(osf, "fetch", lambda *a: (_ for _ in ()).throw(RuntimeError("google down")))
    try:
        w["c"].post("/api/page/orders/sync-sheet", headers=w["pg"])
    except RuntimeError:
        pass
    monkeypatch.setattr(osf, "fetch", real)
    for left in (2, 1, 0):                                                   # the failed try did not use one
        r = w["c"].post("/api/page/orders/sync-sheet", headers=w["pg"])
        assert r.status_code == 200 and r.json()["data"]["syncs_left"] == left
    blocked = w["c"].post("/api/page/orders/sync-sheet", headers=w["pg"])
    assert blocked.status_code == 429 and "3 times a day" in blocked.json()["message"]
    assert w["c"].get("/api/page/google", headers=w["pg"]).json()["data"]["syncs_used_today"] == 3


def test_order_code_that_moved_to_the_sheet_gets_the_shops_contact(world):
    from types import SimpleNamespace
    from app.modules.bot.services.messenger.pipeline import checkout_commands as cc
    from app.shared import order_code
    code = order_code.generate()
    while code.startswith("01"):
        code = order_code.generate()
    assert cc._moved_code(f"amar order {code} er ki obostha?") == code
    assert cc._moved_code("01711111111") is None                         # a phone number, not an order code
    reply = cc._moved_reply(world["db"], SimpleNamespace(id=world["page"].id), code)
    assert code in reply and "দোকানের অর্ডার রেকর্ডে" in reply


# ── Lifetime totals of confirmed orders ───────────────────────────────────────────

def test_confirmed_orders_are_counted_for_good_even_after_they_leave_the_system(world):
    from app.modules.admin.services import overview_service
    from app.modules.customers.services import order_totals
    w = world
    before = order_totals.lifetime(w["db"])
    _, a = _order(w, qty=1, code="91111111111")
    _, b = _order(w, qty=2, code="92222222222")
    _order(w, qty=1, code="93333333333")                                      # never confirmed: not counted
    for o in (a, b):
        assert w["c"].post(f"/api/page/orders/{o.id}/approve", headers=w["pg"]).status_code == 200
    w["c"].post("/api/page/orders/sync-sheet", headers=w["pg"])                 # confirmed orders leave the system
    assert sorted(g.order_code for g in _groups(w)) == ["93333333333"]

    w["db"].expire_all()
    assert (w["page"].orders_completed, float(w["page"].sales_completed)) == (2, 300.0)
    after = order_totals.lifetime(w["db"])
    assert after["orders"] - before["orders"] == 2 and after["sales"] - before["sales"] == 300.0
    me = w["c"].get("/api/page/dashboard", headers=w["pg"]).json()["data"]["orders"]
    assert me["completed_total"] == 2 and me["approved"] == 0                  # the live count is 0, the lifetime one is not
    ov = overview_service.overview(w["db"])
    assert ov["orders"]["completed_total"] >= 2 and ov["pages"]["total"] >= 1
    assert any(p["id"] == str(w["page"].id) and p["completed"] == 2 for p in ov["orders"]["top_pages"]) or len(ov["orders"]["top_pages"]) == 5


def test_a_deleted_page_keeps_its_orders_in_the_system_total(world):
    from app.modules.customers.services import order_totals
    w = world
    _, o = _order(w, qty=1, code="94444444444")
    before = order_totals.lifetime(w["db"])["orders"]
    assert w["c"].post(f"/api/page/orders/{o.id}/approve", headers=w["pg"]).status_code == 200
    w["db"].query(models.OrderGroup).filter_by(page_id=w["page"].id).delete()
    w["db"].commit()
    assert order_totals.lifetime(w["db"])["orders"] == before + 1


def test_a_customer_is_counted_once_per_page_and_another_phone_is_another_customer(world):
    from app.modules.admin.services import overview_service
    from app.modules.customers.services import order_totals
    w = world
    before = order_totals.lifetime(w["db"])
    made = []
    for code, phone in (("95111111111", "01711111111"), ("95222222222", "+8801711111111"), ("95333333333", "01922222222")):
        g, o = _order(w, qty=1, code=code)
        g.customer_phone = phone
        w["db"].commit()
        made.append(o)
    for o in made:
        assert w["c"].post(f"/api/page/orders/{o.id}/approve", headers=w["pg"]).status_code == 200
    w["db"].expire_all()
    assert (w["page"].orders_completed, w["page"].customers_completed) == (3, 2)   # two orders from one person
    after = order_totals.lifetime(w["db"])
    assert after["orders"] - before["orders"] == 3 and after["customers"] - before["customers"] == 2
    assert w["c"].get("/api/page/dashboard", headers=w["pg"]).json()["data"]["orders"]["customers_total"] == 2
    ov = overview_service.overview(w["db"])
    assert ov["pages"]["satisfied"] >= 1 and ov["orders"]["satisfied_customers"] >= 2
    assert not w["db"].query(models.PageCustomer).filter_by(page_id=w["page"].id, key="01711111111").count()   # no phone stored
