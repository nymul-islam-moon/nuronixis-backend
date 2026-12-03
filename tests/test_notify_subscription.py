"""Plan ending / ended / messages low reach the super admin and the Page's manager, and clear themselves."""
import uuid
from datetime import datetime, timedelta

import pytest

try:
    from app import models
    from app.constants import SubscriptionState
    from app.core import auth
    from app.core.database import SessionLocal
    from app.modules.billing.services import subscription_notices as sn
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
    mgr = models.Admin(email=f"sm-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="SM", role="manager", is_active=True)
    db.add(mgr)
    db.commit()
    page = models.Page(page_username=f"sub{tag}", page_password_hash="x", page_name=f"Sub {tag}", manager_id=mgr.id)
    db.add(page)
    db.commit()
    acc = models.PageAccount(page_id=page.id, subscription_state=SubscriptionState.ACTIVE, bundle_pack_name="Gold",
                             server_paid_until=datetime.utcnow() + timedelta(days=2), messages_total_granted=1000,
                             messages_remaining=50)
    db.add(acc)
    db.commit()
    yield dict(db=db, page=page, acc=acc, mgr=mgr)
    db.rollback()
    db.query(models.AdminNotification).filter(models.AdminNotification.page_id == page.id).delete()
    db.query(models.PageAccount).filter_by(page_id=page.id).delete()
    p = db.get(models.Page, page.id)
    if p:
        db.delete(p)
    db.query(models.Admin).filter_by(id=mgr.id).delete()
    db.commit()
    db.close()


def _open(db, page, recipient_id=None):
    q = db.query(models.AdminNotification).filter(models.AdminNotification.page_id == page.id,
                                                  models.AdminNotification.resolved_at.is_(None))
    q = q.filter(models.AdminNotification.recipient_id == recipient_id) if recipient_id else q.filter(models.AdminNotification.recipient_id.is_(None))
    return {n.kind: n for n in q.all()}


def test_ending_soon_and_low_messages_then_renewal_clears_them(world):
    db, page, acc, mgr = world["db"], world["page"], world["acc"], world["mgr"]
    sn.check(db, acc, page)
    for who in (None, mgr.id):
        got = _open(db, page, who)
        assert set(got) == {"subscription_ending", "subscription_messages_low"}
        assert got["subscription_ending"].severity == "warning" and got["subscription_ending"].details["Plan"] == "Gold"
        assert "50 of 1000" in got["subscription_messages_low"].body
    sn.check(db, acc, page)                                                      # the next night: same lines, bumped
    assert _open(db, page)["subscription_ending"].occurrences == 2
    acc.server_paid_until, acc.messages_remaining = datetime.utcnow() + timedelta(days=30), 900
    db.commit()
    sn.after_renewal(db, page.id)
    assert _open(db, page) == {} and _open(db, page, mgr.id) == {}


def test_ended_and_used_up_are_critical(world):
    db, page, acc = world["db"], world["page"], world["acc"]
    acc.subscription_state, acc.server_paid_until = SubscriptionState.GRACE, datetime.utcnow() - timedelta(days=1)
    db.commit()
    sn.check(db, acc, page)
    got = _open(db, page)
    assert set(got) == {"subscription_ended"} and got["subscription_ended"].severity == "critical"
    acc.subscription_state, acc.server_paid_until, acc.messages_remaining = SubscriptionState.HALTED, datetime.utcnow() + timedelta(days=20), 0
    db.commit()
    sn.check(db, acc, page)
    got = _open(db, page)
    assert set(got) == {"subscription_messages_out"} and got["subscription_messages_out"].severity == "critical"


def test_the_nightly_sweep_sends_them(world):
    from app.modules.billing.services import subscription_lifecycle_service as life
    db, page, acc = world["db"], world["page"], world["acc"]
    acc.server_paid_until = datetime.utcnow() - timedelta(hours=1)               # it just ran out
    db.commit()
    life.sweep_lifecycle(db)
    db.refresh(acc)
    assert acc.subscription_state == SubscriptionState.GRACE
    assert "subscription_ended" in _open(db, page)
