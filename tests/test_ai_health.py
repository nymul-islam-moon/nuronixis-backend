"""AI API health: every real OpenAI answer is classified and reported; the dashboard summary and error list."""
import uuid

import httpx2
import openai
import pytest

from app.integrations import ai_health, openai_client, openai_probe
from app.integrations.openai_probe import AiStatus


@pytest.fixture(autouse=True)
def _reset():
    ai_health.reset()
    yield
    ai_health.reset()


@pytest.fixture()
def writes(monkeypatch):
    log = []
    monkeypatch.setattr(ai_health, "_write", lambda kind, http, n: log.append((kind, http, n)))
    return log


def test_definite_errors_report_at_once(writes):
    ai_health.observe_response(401)
    ai_health.observe_response(429, "insufficient_quota")
    assert [w[0] for w in writes] == [AiStatus.INVALID_KEY, AiStatus.NO_CREDIT]


def test_repeated_same_error_is_added_to_the_count(writes, monkeypatch):
    for _ in range(5):
        ai_health.observe_response(401)
    assert len(writes) == 1                              # throttled
    monkeypatch.setattr(ai_health, "REPORT_EVERY_SECONDS", 0.0)
    ai_health.observe_response(401)
    assert writes[-1][2] == 5                            # the 4 held-back failures + this one


def test_temporary_errors_need_three_in_a_row(writes):
    ai_health.observe_response(500)
    ai_health.observe_response(429, "rate_limit_exceeded")
    assert writes == []
    ai_health.observe_response(503)
    assert [w[0] for w in writes] == [AiStatus.PROVIDER_DOWN]


def test_a_success_resets_the_streak_and_is_reported_once_a_minute(writes):
    ai_health.observe_response(500)
    ai_health.observe_response(500)
    ai_health.observe_response(200)
    ai_health.observe_response(500)
    ai_health.observe_response(500)
    assert [w[0] for w in writes] == [None]              # one success write, no error write
    ai_health.observe_response(200)
    assert len(writes) == 1                              # not again within a minute


def test_one_bad_request_does_not_blame_the_key(writes):
    ai_health.observe_response(400)
    ai_health.observe_response(404)
    assert writes == []


def test_transport_errors_count_as_provider_down(writes):
    for _ in range(3):
        ai_health.observe_transport_error()
    assert [w[0] for w in writes] == [AiStatus.PROVIDER_DOWN]


def _client(handler):
    return openai.OpenAI(api_key="sk-test-" + "a" * 30, max_retries=0,
                         http_client=openai_client._ObservedHttpClient(transport=httpx2.MockTransport(handler)))


def test_real_sdk_call_is_observed_for_a_rejected_key(writes):
    handler = lambda req: httpx2.Response(401, json={"error": {"message": "bad", "code": "invalid_api_key"}})
    with pytest.raises(openai.AuthenticationError):
        _client(handler).embeddings.create(model="m", input=["x"])
    assert [w[0] for w in writes] == [AiStatus.INVALID_KEY]


def test_real_sdk_call_is_observed_for_no_credit(writes):
    handler = lambda req: httpx2.Response(429, json={"error": {"message": "q", "code": "insufficient_quota"}})
    with pytest.raises(openai.RateLimitError):
        _client(handler).embeddings.create(model="m", input=["x"])
    assert [w[0] for w in writes] == [AiStatus.NO_CREDIT]


def test_real_sdk_call_is_observed_when_openai_is_unreachable(writes):
    def handler(req):
        raise httpx2.ConnectError("down")
    for _ in range(3):
        with pytest.raises(openai.APIConnectionError):
            _client(handler).embeddings.create(model="m", input=["x"])
    assert [w[0] for w in writes] == [AiStatus.PROVIDER_DOWN]


try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    with SessionLocal() as _db:
        _db.execute(models.AiApiError.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False

db_only = pytest.mark.skipif(not DB_OK, reason="needs the local test database")


@pytest.fixture()
def world():
    from app.core import secret_box
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    sa = models.Admin(email=f"sa-{tag}@t.local", password=auth.hash_password("pw12345678"),
                      full_name="SA", role="super_admin", is_active=True)
    db.add(sa)
    db.query(models.AiApiError).delete()
    db.query(models.AiCredential).delete()
    db.commit()
    hdr = {"Authorization": "Bearer " + auth.create_access_token({"email": sa.email, "type": "admin"})}
    yield dict(db=db, c=TestClient(main.app), hdr=hdr)
    db.rollback()
    db.query(models.AiApiError).delete()
    db.query(models.AiCredential).delete()
    db.query(models.Admin).filter_by(id=sa.id).delete()
    db.commit()
    db.close()


def _active(db, status="working"):
    row = models.AiCredential(label="Main", api_key="sk-x-" + "a" * 30, key_hint="aaaa", is_active=True, status=status)
    db.add(row)
    db.commit()
    return row


@db_only
def test_summary_states(world):
    from app.modules.admin.services import ai_health_service as h
    db = world["db"]
    assert h.summary(db)["state"] == "not_configured"
    row = _active(db)
    assert h.summary(db)["state"] == "ok"
    h.record_error(db, AiStatus.INVALID_KEY, 401)
    s = h.summary(db)
    assert s["state"] == "down" and s["failed_last_hour"] == 1 and s["since"] and "rejected" in s["message"]
    h.record_error(db, AiStatus.INVALID_KEY, 401, n=4)
    assert db.query(models.AiApiError).count() == 1 and h.summary(db)["failed_last_hour"] == 5
    h.record_success(db)
    assert h.summary(db)["state"] == "ok"
    db.refresh(row)
    assert row.status == "working"


@db_only
def test_endpoints_and_clear(world):
    from app.modules.admin.services import ai_health_service as h
    db, c, hdr = world["db"], world["c"], world["hdr"]
    _active(db)
    h.record_error(db, AiStatus.NO_CREDIT, 429)
    health = c.get("/api/admin/ai-api/health", headers=hdr).json()["data"]
    assert health["state"] == "down" and health["status"] == "no_credit"
    errs = c.get("/api/admin/ai-api/errors", headers=hdr).json()["data"]
    assert errs["count"] == 1 and errs["items"][0]["kind"] == "no_credit"
    assert "sk-" not in c.get("/api/admin/ai-api/errors", headers=hdr).text
    assert c.delete("/api/admin/ai-api/errors", headers=hdr).json()["data"]["cleared"] == 1
    assert c.get("/api/admin/ai-api/errors", headers=hdr).json()["data"]["count"] == 0


@db_only
def test_scheduled_check_updates_the_key_and_lists_the_error(world, monkeypatch):
    from app.modules.admin.services import ai_health_service as h
    db = world["db"]
    row = _active(db)
    monkeypatch.setattr(openai_probe, "probe", lambda key: (AiStatus.INVALID_KEY, openai_probe.detail_for(AiStatus.INVALID_KEY)))
    assert h.run_scheduled_check(db) == AiStatus.INVALID_KEY
    db.refresh(row)
    assert row.status == "invalid_key" and row.last_checked_at
    assert db.query(models.AiApiError).count() == 1
    monkeypatch.setattr(openai_probe, "probe", lambda key: (AiStatus.WORKING, "ok"))
    assert h.run_scheduled_check(db) == AiStatus.WORKING
    db.refresh(row)
    assert row.status == "working"


@db_only
def test_scheduled_check_without_a_key_does_nothing(world):
    from app.modules.admin.services import ai_health_service as h
    assert h.run_scheduled_check(world["db"]) is None
