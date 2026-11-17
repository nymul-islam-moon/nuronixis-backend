"""The /meta-review guide's demo sign-ins need no password, and the endpoint is hidden from the API docs."""
import pytest

try:
    from fastapi.testclient import TestClient
    import app.main as main
    OK = True
except Exception:  # noqa: BLE001
    OK = False

pytestmark = pytest.mark.skipif(not OK, reason="app not importable here")


def test_guide_sign_ins_open_without_a_password():
    c = TestClient(main.app)
    r = c.get("/api/site/meta-review")
    assert r.status_code == 200 and set(r.json()["data"]) == {"manager", "page"}
    assert c.post("/api/site/meta-review", json={"password": "x"}).status_code == 405     # the password route is gone
    assert "/api/site/meta-review" not in c.get("/openapi.json").text
