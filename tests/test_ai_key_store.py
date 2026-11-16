"""The active key comes from the database: cache, hot swap, no key."""
import pytest

from app.integrations import ai_key_store, openai_client
from app.integrations.openai_client import AiNotConfiguredError
from app.core.circuit_breaker import CircuitOpenError


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    ai_key_store.clear_cache()
    monkeypatch.setattr(ai_key_store, "_remote_version", lambda: "v1")
    monkeypatch.setattr(openai_client, "_client", None)
    monkeypatch.setattr(openai_client, "_client_fingerprint", None)
    yield
    ai_key_store.clear_cache()


def _db_returns(monkeypatch, box):
    monkeypatch.setattr(ai_key_store, "_load_from_db", lambda: box["key"])


def test_not_configured_is_a_circuit_open_error(monkeypatch):
    _db_returns(monkeypatch, {"key": None})
    with pytest.raises(AiNotConfiguredError) as e:
        openai_client.get_client()
    assert isinstance(e.value, CircuitOpenError)


def test_key_is_cached_then_swapped_on_version_change(monkeypatch):
    box = {"key": "sk-one-" + "a" * 30}
    _db_returns(monkeypatch, box)
    v = {"v": "v1"}
    monkeypatch.setattr(ai_key_store, "_remote_version", lambda: v["v"])
    monkeypatch.setattr(ai_key_store, "VERSION_POLL_SECONDS", 0.0)
    c1 = openai_client.get_client()
    box["key"] = "sk-two-" + "b" * 30
    assert openai_client.get_client() is c1            # same key version -> cached, same client
    v["v"] = "v2"                                      # another process activated a new key
    c2 = openai_client.get_client()
    assert c2 is not c1 and c2.api_key.startswith("sk-two-")


def test_breaker_resets_when_the_key_changes(monkeypatch):
    box = {"key": "sk-one-" + "a" * 30}
    _db_returns(monkeypatch, box)
    monkeypatch.setattr(ai_key_store, "VERSION_POLL_SECONDS", 0.0)
    v = {"v": "v1"}
    monkeypatch.setattr(ai_key_store, "_remote_version", lambda: v["v"])
    openai_client.get_client()
    for _ in range(3):
        openai_client.openai_breaker.record_failure()
    assert openai_client.openai_breaker.is_open()
    box["key"], v["v"] = "sk-new-" + "c" * 30, "v2"
    openai_client.get_client()
    assert not openai_client.openai_breaker.is_open()


def test_env_key_is_never_used(monkeypatch):
    monkeypatch.setenv("OPEN_AI_API_KEY", "sk-from-env-" + "x" * 30)
    _db_returns(monkeypatch, {"key": None})
    with pytest.raises(AiNotConfiguredError):
        openai_client.get_client()
