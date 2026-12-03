"""The login-signing key has no public fallback: the app refuses to start without a real one."""
import pytest
from pydantic import ValidationError

from app.core.settings import Settings

OLD_PLACEHOLDER = "your-very-secret-random-key-minimum-32-characters-make-it-very-random-and-secure"


def _settings(monkeypatch, value):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    if value is not None:
        monkeypatch.setenv("SECRET_KEY", value)
    return Settings(_env_file=None)


def test_missing_key_is_refused(monkeypatch):
    with pytest.raises(ValidationError):
        _settings(monkeypatch, None)


def test_old_public_placeholder_is_refused(monkeypatch):
    with pytest.raises(ValidationError):
        _settings(monkeypatch, OLD_PLACEHOLDER)


def test_short_key_is_refused(monkeypatch):
    with pytest.raises(ValidationError):
        _settings(monkeypatch, "too-short")


def test_a_long_random_key_is_accepted(monkeypatch):
    assert _settings(monkeypatch, "x" * 48).SECRET_KEY == "x" * 48
