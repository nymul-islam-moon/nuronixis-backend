"""The /meta-review guide hands out the demo sign-ins only for the right password."""
import pytest

try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app.modules.site.services.meta_review_service import GUIDE_PASSWORD
    OK = True
except Exception:  # noqa: BLE001
    OK = False

pytestmark = pytest.mark.skipif(not OK, reason="app not importable here")


def test_guide_needs_the_right_password():
    c = TestClient(main.app)
    assert c.post("/api/site/meta-review", json={"password": "wrong"}).status_code == 403
    r = c.post("/api/site/meta-review", json={"password": GUIDE_PASSWORD})
    assert r.status_code == 200
    assert set(r.json()["data"]) == {"manager", "page"}
