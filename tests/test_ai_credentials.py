"""AI API keys: classification of OpenAI answers, and the super-admin CRUD (probe is mocked)."""
import uuid

import pytest

from app.integrations import openai_probe
from app.integrations.openai_probe import AiStatus


@pytest.mark.parametrize("code,err,want", [
    (200, None, AiStatus.WORKING), (401, None, AiStatus.INVALID_KEY), (403, None, AiStatus.INVALID_KEY),
    (429, "insufficient_quota", AiStatus.NO_CREDIT), (429, "rate_limit_exceeded", AiStatus.RATE_LIMITED),
    (500, None, AiStatus.PROVIDER_DOWN), (503, None, AiStatus.PROVIDER_DOWN), (400, None, AiStatus.OTHER),
])
def test_classify_http(code, err, want):
    assert openai_probe.classify_http(code, err) == want


def test_classify_exception_types():
    import httpx2
    import openai
    req = httpx2.Request("POST", "https://api.openai.com/v1/embeddings")
    resp = lambda c: httpx2.Response(c, request=req)
    assert openai_probe.classify_exception(openai.AuthenticationError("x", response=resp(401), body=None)) == AiStatus.INVALID_KEY
    quota = openai.RateLimitError("x", response=resp(429), body={"code": "insufficient_quota"})
    assert openai_probe.classify_exception(quota) == AiStatus.NO_CREDIT
    assert openai_probe.classify_exception(openai.APIConnectionError(request=req)) == AiStatus.PROVIDER_DOWN
    assert openai_probe.classify_exception(ValueError("boom")) == AiStatus.OTHER


try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    with SessionLocal() as _db:
        _db.execute(models.AiCredential.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False

db_only = pytest.mark.skipif(not DB_OK, reason="needs the local test database")


@pytest.fixture()
def world(monkeypatch):
    from app.core import secret_box
    monkeypatch.setattr(secret_box, "encryption_available", lambda: True)
    state = {"result": AiStatus.WORKING, "calls": 0}

    def fake_probe(key):
        state["calls"] += 1
        return state["result"], openai_probe.detail_for(state["result"])
    monkeypatch.setattr(openai_probe, "probe", fake_probe)
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    sa = models.Admin(email=f"sa-{tag}@t.local", password=auth.hash_password("pw12345678"),
                      full_name="SA", role="super_admin", is_active=True)
    mg = models.Admin(email=f"mg-{tag}@t.local", password=auth.hash_password("pw12345678"),
                      full_name="MG", role="manager", is_active=True)
    db.add_all([sa, mg])
    db.commit()
    prior = [(c.id, c.is_active) for c in db.query(models.AiCredential).all()]
    db.query(models.AiCredential).update({models.AiCredential.is_active: False})
    db.commit()
    hdr = lambda e: {"Authorization": "Bearer " + auth.create_access_token({"email": e, "type": "admin"})}
    ctx = dict(db=db, c=TestClient(main.app), sa=hdr(sa.email), mg=hdr(mg.email), state=state, ids=[])
    yield ctx
    db.rollback()
    db.query(models.AiCredential).filter(models.AiCredential.id.in_(ctx["ids"])).delete(synchronize_session=False)
    for cid, was in prior:
        db.query(models.AiCredential).filter_by(id=cid).update({models.AiCredential.is_active: was})
    db.query(models.Admin).filter(models.Admin.id.in_([sa.id, mg.id])).delete(synchronize_session=False)
    db.commit()
    db.close()


def _add(w, label="Main", key="sk-test-" + "a" * 30):
    r = w["c"].post("/api/admin/ai-api", json={"label": label, "api_key": key}, headers=w["sa"])
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    w["ids"].append(uuid.UUID(d["id"]))
    return d


@db_only
def test_create_never_returns_the_key_and_stores_it_encrypted(world):
    d = _add(world, key="sk-secret-" + "z" * 30)
    assert "api_key" not in d and d["key_hint"] == "zzzz" and d["status"] == "unknown"     # saved, not checked
    listed = world["c"].get("/api/admin/ai-api", headers=world["sa"]).text
    assert "sk-secret" not in listed


@db_only
def test_only_super_admin(world):
    assert world["c"].get("/api/admin/ai-api", headers=world["mg"]).status_code in (401, 403)


@db_only
def test_activate_keeps_one_active_key(world):
    a, b = _add(world, "A"), _add(world, "B")
    c = world["c"]
    assert c.post(f"/api/admin/ai-api/{a['id']}/activate", headers=world["sa"]).status_code == 200
    assert c.post(f"/api/admin/ai-api/{b['id']}/activate", headers=world["sa"]).status_code == 200
    items = c.get("/api/admin/ai-api", headers=world["sa"]).json()["data"]["items"]
    active = [i["id"] for i in items if i["is_active"]]
    assert active == [b["id"]]


@db_only
def test_every_key_can_be_turned_off(world):
    a, b = _add(world, "A"), _add(world, "B")
    c, sa = world["c"], world["sa"]
    c.post(f"/api/admin/ai-api/{a['id']}/activate", headers=sa)
    r = c.post(f"/api/admin/ai-api/{a['id']}/deactivate", headers=sa)
    assert r.status_code == 200 and r.json()["data"]["is_active"] is False
    assert c.post(f"/api/admin/ai-api/{b['id']}/deactivate", headers=sa).status_code == 200     # already off: no change
    items = c.get("/api/admin/ai-api", headers=sa).json()["data"]["items"]
    assert not any(i["is_active"] for i in items)
    assert c.delete(f"/api/admin/ai-api/{a['id']}", headers=sa).status_code == 200            # off, so deletable
    assert world["state"]["calls"] == 0                                                      # no OpenAI call


@db_only
def test_only_the_check_button_contacts_openai(world):
    c, sa = world["c"], world["sa"]
    a = _add(world, "A")                                                            # save
    c.put(f"/api/admin/ai-api/{a['id']}", json={"api_key": "sk-other-" + "b" * 30}, headers=sa)   # new key value
    c.put(f"/api/admin/ai-api/{a['id']}", json={"label": "Renamed"}, headers=sa)
    c.post(f"/api/admin/ai-api/{a['id']}/activate", headers=sa)                     # activate
    c.get("/api/admin/ai-api/health", headers=sa)                                   # the panel's status poll
    assert world["state"]["calls"] == 0
    row = c.get("/api/admin/ai-api", headers=sa).json()["data"]["items"]
    assert [i["status"] for i in row if i["id"] == a["id"]] == ["unknown"]
    c.post(f"/api/admin/ai-api/{a['id']}/check", headers=sa)                        # the Check button
    assert world["state"]["calls"] == 1
    assert c.post("/api/admin/ai-api/check-active", headers=sa).status_code in (404, 405)    # no check at login


@db_only
def test_active_key_cannot_be_deleted_inactive_can(world):
    a, b = _add(world, "A"), _add(world, "B")
    c = world["c"]
    c.post(f"/api/admin/ai-api/{a['id']}/activate", headers=world["sa"])
    assert c.delete(f"/api/admin/ai-api/{a['id']}", headers=world["sa"]).status_code == 409
    assert c.delete(f"/api/admin/ai-api/{b['id']}", headers=world["sa"]).status_code == 200


@db_only
def test_check_records_status(world):
    a = _add(world)
    world["state"]["result"] = AiStatus.INVALID_KEY
    d = world["c"].post(f"/api/admin/ai-api/{a['id']}/check", headers=world["sa"]).json()["data"]
    assert d["status"] == "invalid_key" and d["last_error_at"]


@db_only
def test_refuses_to_store_without_encryption_key(world, monkeypatch):
    from app.core import secret_box
    monkeypatch.setattr(secret_box, "encryption_available", lambda: False)
    r = world["c"].post("/api/admin/ai-api", json={"label": "x", "api_key": "sk-" + "a" * 30}, headers=world["sa"])
    assert r.status_code == 503


# ── Server-side lists: keys and errors answer one page at a time ───────────────────────────────

@db_only
def test_keys_are_listed_one_page_at_a_time_with_search_and_sort(world):
    w = world
    for label in ("Zeta key", "Alpha key", "Mid key"):
        _add(w, label=label)
    r = w["c"].get("/api/admin/ai-api?limit=2&offset=0&sort=label&order=asc", headers=w["sa"]).json()["data"]
    assert [i["label"] for i in r["items"]] == ["Alpha key", "Mid key"]
    assert r["pagination"]["count"] == 3 and r["pagination"]["has_next"] is True and r["pagination"]["limit"] == 2
    nxt = w["c"].get("/api/admin/ai-api?limit=2&offset=2&sort=label&order=asc", headers=w["sa"]).json()["data"]
    assert [i["label"] for i in nxt["items"]] == ["Zeta key"] and nxt["pagination"]["has_next"] is False
    found = w["c"].get("/api/admin/ai-api?q=mid", headers=w["sa"]).json()["data"]
    assert [i["label"] for i in found["items"]] == ["Mid key"] and "api_key" not in found["items"][0]


@db_only
def test_a_list_sorted_by_an_unknown_field_is_refused(world):
    for url in ("/api/admin/ai-api?sort=api_key", "/api/admin/ai-api/errors?sort=message"):
        assert world["c"].get(url, headers=world["sa"]).status_code == 422
    assert world["c"].get("/api/admin/ai-api/errors", headers=world["mg"]).status_code in (401, 403)


@db_only
def test_errors_are_listed_one_page_at_a_time_newest_first(world):
    w = world
    tag = uuid.uuid4().hex[:8]
    from datetime import datetime, timedelta
    now = datetime.utcnow()
    rows = [models.AiApiError(fingerprint=f"{tag}:{k}", key_label=f"Key {tag}", kind=k, message=f"{k} happened",
                              count=n, first_seen=now - timedelta(hours=h), last_seen=now - timedelta(minutes=h))
            for k, n, h in (("invalid_key", 5, 3), ("no_credit", 1, 2), ("rate_limited", 9, 1))]
    w["db"].add_all(rows)
    w["db"].commit()
    try:
        url = f"/api/admin/ai-api/errors?q={tag}"
        r = w["c"].get(url + "&limit=2", headers=w["sa"]).json()["data"]
        assert [i["kind"] for i in r["items"]] == ["rate_limited", "no_credit"]          # last_seen, newest first
        assert r["pagination"]["count"] == 3 and r["pagination"]["has_next"] is True
        top = w["c"].get(url + "&sort=count&order=desc&limit=1", headers=w["sa"]).json()["data"]
        assert [i["kind"] for i in top["items"]] == ["rate_limited"] and top["items"][0]["count"] == 9
    finally:
        w["db"].query(models.AiApiError).filter(models.AiApiError.fingerprint.like(f"{tag}:%")).delete(synchronize_session=False)
        w["db"].commit()
