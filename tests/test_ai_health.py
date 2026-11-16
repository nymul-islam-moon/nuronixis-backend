"""AI API health: every real OpenAI answer is classified and reported; the dashboard summary and error list."""
import uuid
from datetime import datetime, timedelta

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
def test_check_key_updates_the_key_and_lists_the_error(world, monkeypatch):
    from app.modules.admin.services import ai_health_service as h
    db = world["db"]
    row = _active(db)
    monkeypatch.setattr(openai_probe, "probe", lambda key: (AiStatus.INVALID_KEY, openai_probe.detail_for(AiStatus.INVALID_KEY)))
    assert h.check_key(db, row)["status"] == AiStatus.INVALID_KEY
    db.refresh(row)
    assert row.status == "invalid_key" and row.last_checked_at
    assert db.query(models.AiApiError).count() == 1
    monkeypatch.setattr(openai_probe, "probe", lambda key: (AiStatus.WORKING, "ok"))
    assert h.check_key(db, row)["status"] == AiStatus.WORKING
    db.refresh(row)
    assert row.status == "working"


@db_only
def test_check_active_after_login_skips_a_recent_check_and_handles_no_key(world, monkeypatch):
    from app.modules.admin.services import ai_health_service as h
    db = world["db"]
    assert h.check_active(db)["state"] == "not_configured"          # no key: nothing to check, no error
    row = _active(db)
    calls = []
    monkeypatch.setattr(openai_probe, "probe", lambda key: (calls.append(1) or AiStatus.NO_CREDIT, "x"))
    assert h.check_active(db)["state"] == "down" and len(calls) == 1
    assert h.check_active(db)["state"] == "down" and len(calls) == 1   # checked a moment ago: not asked again
    db.refresh(row)
    row.last_checked_at = datetime.utcnow() - timedelta(minutes=5)
    db.commit()
    h.check_active(db)
    assert len(calls) == 2


@db_only
def test_check_active_endpoint_and_check_button_use_the_same_check(world, monkeypatch):
    db, c, hdr = world["db"], world["c"], world["hdr"]
    row = _active(db)
    monkeypatch.setattr(openai_probe, "probe", lambda key: (AiStatus.NO_CREDIT, openai_probe.detail_for(AiStatus.NO_CREDIT)))
    assert c.post("/api/admin/ai-api/check-active", headers=hdr).json()["data"]["status"] == "no_credit"
    row.last_checked_at = None
    db.commit()
    assert c.post(f"/api/admin/ai-api/{row.id}/check", headers=hdr).json()["data"]["status"] == "no_credit"
    assert c.get("/api/admin/ai-api/errors", headers=hdr).json()["data"]["count"] == 1   # same error group, counted twice


def test_nothing_checks_the_key_on_a_timer():
    from pathlib import Path
    from app.worker_settings import WorkerSettings
    assert not any("ai_api" in getattr(j.coroutine, "__name__", "") for j in WorkerSettings.cron_jobs)
    assert not (Path(__file__).parent.parent / "app/modules/admin/services/ai_health_task.py").exists()


def _ai_notices(db):
    return db.query(models.AdminNotification).filter_by(dedupe_key="ai:down").order_by(models.AdminNotification.created_at).all()


@db_only
def test_an_ai_problem_raises_one_notice_and_working_again_resolves_it(world):
    from app.modules.admin.services import ai_health_service as h
    db = world["db"]
    db.query(models.AdminNotification).filter_by(dedupe_key="ai:down").delete()
    db.commit()
    _active(db)
    h.record_error(db, AiStatus.NO_CREDIT, 429)
    h.record_error(db, AiStatus.NO_CREDIT, 429)
    rows = _ai_notices(db)
    assert len(rows) == 1 and rows[0].occurrences == 2 and rows[0].severity == "critical" and rows[0].category == "ai"
    assert rows[0].details["Problem"] == "No credit" and rows[0].link == "/admin/ai-api" and rows[0].resolved_at is None
    h.record_success(db)
    db.refresh(rows[0])
    assert rows[0].resolved_at is not None and rows[0].details["Outcome"] == "The AI API works again"
    db.query(models.AdminNotification).filter_by(dedupe_key="ai:down").delete()
    db.commit()


@db_only
def test_a_temporary_problem_is_a_warning_and_an_inactive_key_never_alarms(world, monkeypatch):
    from app.modules.admin.services import ai_health_service as h
    db = world["db"]
    db.query(models.AdminNotification).filter_by(dedupe_key="ai:down").delete()
    db.commit()
    _active(db)
    h.record_error(db, AiStatus.PROVIDER_DOWN)
    assert _ai_notices(db)[0].severity == "warning"
    spare = models.AiCredential(label="Spare", api_key="sk-y-" + "b" * 30, key_hint="bbbb", is_active=False, status="working")
    db.add(spare)
    db.commit()
    monkeypatch.setattr(openai_probe, "probe", lambda key: (AiStatus.INVALID_KEY, "x"))
    h.check_key(db, spare)                                        # checking a spare key that fails
    assert len(_ai_notices(db)) == 1 and _ai_notices(db)[0].occurrences == 1
    db.query(models.AdminNotification).filter_by(dedupe_key="ai:down").delete()
    db.commit()


@db_only
def test_activating_a_working_key_resolves_the_alarm(world, monkeypatch):
    from app.core import secret_box
    from app.modules.admin.services import ai_credential_service as cs, ai_health_service as h
    db = world["db"]
    db.query(models.AdminNotification).filter_by(dedupe_key="ai:down").delete()
    db.commit()
    _active(db)
    h.record_error(db, AiStatus.INVALID_KEY, 401)
    monkeypatch.setattr(secret_box, "encryption_available", lambda: True)
    monkeypatch.setattr(openai_probe, "probe", lambda key: (AiStatus.WORKING, "ok"))
    new = cs.create(db, "New", "sk-new-" + "c" * 30)
    cs.activate(db, uuid.UUID(new["id"]))
    row = _ai_notices(db)[0]
    db.refresh(row)
    assert row.resolved_at is not None and "New" in row.details["Outcome"]
    db.query(models.AdminNotification).filter_by(dedupe_key="ai:down").delete()
    db.commit()
