"""The /meta-review guide hands out the demo sign-ins only for the right password."""
import pytest

try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app.core.settings import settings
    OK = True
except Exception:  # noqa: BLE001
    OK = False

pytestmark = pytest.mark.skipif(not OK, reason="app not importable here")


def test_guide_is_locked_without_a_password_setting(monkeypatch):
    monkeypatch.setattr(settings, "META_REVIEW_PASSWORD", None)
    r = TestClient(main.app).post("/api/site/meta-review", json={"password": "x"})
    assert r.status_code == 404


def test_guide_needs_the_right_password(monkeypatch):
    monkeypatch.setattr(settings, "META_REVIEW_PASSWORD", "open-sesame-1")
    c = TestClient(main.app)
    assert c.post("/api/site/meta-review", json={"password": "wrong"}).status_code == 403
    r = c.post("/api/site/meta-review", json={"password": "open-sesame-1"})
    assert r.status_code == 200
    assert set(r.json()["data"]) == {"manager", "page"}
