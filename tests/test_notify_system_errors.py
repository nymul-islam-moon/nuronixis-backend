"""A new kind of server error tells the super admin once; repeats and browser reports do not; a burst is capped."""
import uuid

import pytest

try:
    from app import models
    from app.core.database import SessionLocal
    from app.modules.ops.services import error_tracker
    with SessionLocal() as _db:
        _db.execute(models.AdminNotification.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False

pytestmark = pytest.mark.skipif(not DB_OK, reason="needs the local test database")


@pytest.fixture()
def tag(monkeypatch):
    monkeypatch.setattr(error_tracker, "_cap_window", [0.0, 0])
    t = uuid.uuid4().hex[:8]
    yield t
    db = SessionLocal()
    db.query(models.AdminNotification).filter(models.AdminNotification.kind == "system_error",
                                              models.AdminNotification.title.like(f"%{t}%")).delete(synchronize_session=False)
    db.query(models.SystemErrorGroup).filter(models.SystemErrorGroup.error_type.like(f"%{t}%")).delete(synchronize_session=False)
    db.commit()
    db.close()


def _notices(t):
    db = SessionLocal()
    try:
        return db.query(models.AdminNotification).filter(models.AdminNotification.kind == "system_error",
                                                         models.AdminNotification.title.like(f"%{t}%")).all()
    finally:
        db.close()


def test_first_time_only_and_not_for_browser_reports(tag):
    ev = {"source": "worker", "error_type": f"KeyError{tag}", "message": "boom 1", "location": f"app/x.py:{tag}"}
    error_tracker.record(ev)
    error_tracker.record({**ev, "message": "boom 2"})                     # the same error again
    rows = _notices(tag)
    assert len(rows) == 1 and rows[0].severity == "critical" and rows[0].category == "system"
    assert rows[0].link == "/console/system?tab=errors" and rows[0].details["Where"] == f"app/x.py:{tag}"
    error_tracker.record({"source": "frontend", "error_type": f"TypeError{tag}", "message": "x", "location": None})
    assert len(_notices(tag)) == 1


def test_a_burst_of_different_errors_is_capped(tag, monkeypatch):
    monkeypatch.setattr(error_tracker, "NOTICE_CAP_PER_HOUR", 3)
    for i in range(6):
        error_tracker.record({"source": "backend", "error_type": f"E{i}{tag}", "message": "m", "location": f"a.py:{i}{tag}"})
    assert len(_notices(tag)) == 3
