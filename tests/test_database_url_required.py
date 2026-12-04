"""The database connection string has no public fallback: the app refuses to start without it."""
import pytest
from pydantic import ValidationError

from app.core.settings import Settings


def _settings(monkeypatch, url):
    monkeypatch.setenv("SECRET_KEY", "x" * 48)   # only DATABASE_URL is under test here
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if url is not None:
        monkeypatch.setenv("DATABASE_URL", url)
    return Settings(_env_file=None)


def test_missing_database_url_is_refused(monkeypatch):
    with pytest.raises(ValidationError):
        _settings(monkeypatch, None)


def test_a_database_url_is_accepted(monkeypatch):
    url = "postgresql://user:secret@db:5432/app"
    assert _settings(monkeypatch, url).DATABASE_URL == url
