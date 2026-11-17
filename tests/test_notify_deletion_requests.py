"""Deletion requests reach the super admin and leave the open list once handled."""
import uuid

import pytest

try:
    from app import models
    from app.core.database import SessionLocal
    from app.modules.pages.services import deletion_request_service as drs, meta_compliance_service as mcs
    with SessionLocal() as _db:
        _db.execute(models.AdminNotification.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False

pytestmark = pytest.mark.skipif(not DB_OK, reason="needs the local test database")


@pytest.fixture()
def world():
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    page = models.Page(page_username=f"dl{tag}", page_password_hash="x", page_name=f"Del {tag}")
    db.add(page)
    db.commit()
    yield dict(db=db, page=page, tag=tag)
    db.rollback()
    db.query(models.AdminNotification).filter(models.AdminNotification.dedupe_key.like(f"%{page.id}%")).delete(synchronize_session=False)
    db.query(models.AccountDeletionRequest).filter_by(page_id=page.id).delete()
    db.delete(db.get(models.Page, page.id))
    db.commit()
    db.close()


def _line(db, page):
    return (db.query(models.AdminNotification).filter_by(dedupe_key=f"deletion:{page.id}")
            .order_by(models.AdminNotification.created_at.desc()).first())


def test_request_then_reject_then_ask_again_then_approve(world):
    db, page = world["db"], world["page"]
    row = drs.request(db, page.id)
    n = _line(db, page)
    assert n.kind == "account_deletion_request" and n.severity == "warning" and n.link == "/console/deletion-requests"
    drs.request(db, page.id)                                         # asking twice while pending: still one line
    assert db.query(models.AdminNotification).filter_by(dedupe_key=f"deletion:{page.id}").count() == 1
    drs.reject(db, row.id, "sa@x", "Pay the open invoice first")
    db.refresh(n)
    assert n.resolved_at is not None and n.details["Outcome"] == "Rejected: Pay the open invoice first"
    row = drs.request(db, page.id)                                   # a new request after a rejection: a new line
    n2 = _line(db, page)
    assert n2.id != n.id and n2.resolved_at is None
    drs.approve(db, row.id, "sa@x")
    db.refresh(n2)
    assert n2.details["Outcome"] == "Approved"


def test_the_owner_cancelling_resolves_it(world):
    db, page = world["db"], world["page"]
    drs.request(db, page.id)
    drs.cancel(db, page.id)
    assert _line(db, page).details["Outcome"] == "Cancelled by the owner"


def test_meta_data_deletion_is_announced_and_completed(world, monkeypatch):
    db = world["db"]
    monkeypatch.setattr(mcs, "_disconnect_user_pages", lambda db, fb, reason: 2)
    req = mcs.create_deletion_request(db, "fb-" + world["tag"])
    n = db.query(models.AdminNotification).filter_by(dedupe_key=f"meta-deletion:{req.id}").one()
    assert n.title.endswith("2 Pages") and n.details["Confirmation code"] == req.confirmation_code
    mcs.complete_deletion_request(db, str(req.id))
    db.refresh(n)
    assert n.resolved_at is not None and n.details["Outcome"] == "Completed"
    db.delete(n)
    db.query(models.MetaDeletionRequest).filter_by(id=req.id).delete()
    db.commit()
