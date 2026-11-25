"""Page deletion: the owner asks, the Page and all its data are removed within 24 hours; the owner can cancel."""
import uuid
from datetime import datetime, timedelta

import pytest

try:
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    from app.modules.pages.services import deletion_request_service as svc
    with SessionLocal() as _db:
        _db.execute(models.Admin.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False

pytestmark = pytest.mark.skipif(not DB_OK, reason="needs the local test database")

PW = "pw12345678"


@pytest.fixture()
def page():
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    p = models.Page(page_username=f"dl{tag}", page_name=f"Delete Shop {tag}",
                    page_password_hash=auth.hash_password(PW))
    db.add(p)
    db.commit()
    yield db, p
    db.rollback()
    db.query(models.AccountDeletionRequest).filter_by(page_id=p.id).delete()
    db.query(models.Page).filter_by(id=p.id).delete()
    db.commit()
    db.close()


def test_request_needs_password_and_exact_name(page):
    db, p = page
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as bad_pw:
        svc.schedule(db, p, "wrong-password", p.page_name)
    assert bad_pw.value.status_code == 403
    with pytest.raises(HTTPException) as bad_name:
        svc.schedule(db, p, PW, "not the name")
    assert bad_name.value.status_code == 400
    assert svc.get_for_page(db, p.id) is None


def test_request_is_scheduled_for_the_next_nightly_run_within_24_hours(page):
    db, p = page
    row = svc.schedule(db, p, PW, p.page_name.upper())          # name check ignores case
    assert row.status == "scheduled"
    from app.modules.ops.services import scheduler_service as sch
    job = sch.JOBS["page_deletions"]
    assert "daily_utc" in job                                                   # the nightly job, not an hourly one
    assert (row.expires_at.hour, row.expires_at.minute) == job["daily_utc"]     # exactly a nightly run
    assert timedelta(0) < row.expires_at - row.requested_at <= timedelta(hours=24)
    assert svc.payload(row)["status"] == "scheduled"


def test_owner_can_cancel_before_the_time(page):
    db, p = page
    svc.schedule(db, p, PW, p.page_name)
    svc.cancel(db, p.id)
    assert svc.get_for_page(db, p.id) is None


def test_due_pages_are_removed_and_not_due_ones_are_kept(page):
    db, p = page
    other = models.Page(page_username=f"dl{uuid.uuid4().hex[:8]}", page_name="Keep", page_password_hash="x")
    db.add(other)
    db.commit()
    try:
        row = svc.schedule(db, p, PW, p.page_name)
        row.expires_at = datetime.utcnow() - timedelta(minutes=1)     # its time has come
        db.add(models.AccountDeletionRequest(page_id=other.id, status="scheduled",
                                             requested_at=datetime.utcnow(),
                                             expires_at=datetime.utcnow() + timedelta(hours=5)))
        db.commit()
        removed = svc.run_due(db)
        assert removed >= 1
        assert db.query(models.Page).filter_by(id=p.id).first() is None
        assert db.query(models.Page).filter_by(id=other.id).first() is not None
        assert db.query(models.AccountDeletionRequest).filter_by(page_id=other.id).first() is not None
    finally:
        db.query(models.AccountDeletionRequest).filter_by(page_id=other.id).delete()
        db.query(models.Page).filter_by(id=other.id).delete()
        db.commit()
