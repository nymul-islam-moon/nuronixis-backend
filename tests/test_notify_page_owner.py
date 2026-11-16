"""The Page owner hears about their products, their plan and their deletion request."""
import uuid
from datetime import datetime, timedelta

import pytest

try:
    from app import models
    from app.constants import SubscriptionState
    from app.core.database import SessionLocal
    from app.modules.admin.services import notification_service as ns
    from app.modules.billing.services import subscription_notices as sn
    from app.modules.catalog.services import review_notices
    from app.modules.pages.services import deletion_request_service as drs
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
    page = models.Page(page_username=f"po{tag}", page_password_hash="x", page_name=f"Owner {tag}")
    db.add(page)
    db.commit()
    yield dict(db=db, page=page)
    db.rollback()
    db.query(models.AdminNotification).filter(models.AdminNotification.page_id == page.id).delete()
    db.query(models.AccountDeletionRequest).filter_by(page_id=page.id).delete()
    db.query(models.PageAccount).filter_by(page_id=page.id).delete()
    db.delete(db.get(models.Page, page.id))
    db.commit()
    db.close()


def _mine(db, page, kind=None):
    q = db.query(models.AdminNotification).filter_by(recipient_page_id=page.id)
    if kind:
        q = q.filter_by(kind=kind)
    return q.order_by(models.AdminNotification.created_at).all()


def test_products_approved_and_rejected(world):
    db, page = world["db"], world["page"]
    review_notices.tell_owner(db, page.id, approved=True, names=[f"Item {i}" for i in range(7)])
    review_notices.tell_owner(db, page.id, approved=False, names=["Bad photo shirt"], reason="Photo is blurry")
    ok_, bad = _mine(db, page, "products_approved")[0], _mine(db, page, "products_rejected")[0]
    assert ok_.title == "7 products approved" and ok_.details["Products"].endswith("and 2 more") and ok_.link == "/page/products"
    assert bad.severity == "warning" and bad.body == "Reason: Photo is blurry" and bad.link == "/page/upload"
    review_notices.tell_owner(db, page.id, approved=True, names=[])        # nothing to say
    assert len(_mine(db, page, "products_approved")) == 1


def test_approved_variants_count_as_their_products(world):
    from types import SimpleNamespace as Row
    db, page = world["db"], world["page"]
    rows = [Row(base_name="Miniket Rice", product_name=f"Miniket Rice ({s})") for s in ("1kg", "5kg", "10kg")] + \
           [Row(base_name=None, product_name="White Sugar")]
    review_notices.tell_owner(db, page.id, approved=True, names=review_notices.product_names(rows), variants=len(rows))
    note = _mine(db, page, "products_approved")[0]
    assert note.title == "2 products approved"
    assert note.details["Products"] == "Miniket Rice, White Sugar" and note.details["Variants"] == 4


def test_plan_assigned_topped_up_and_ending(world):
    db, page = world["db"], world["page"]
    sn.tell_owner_plan(db, page.id, plan="Gold", until=datetime(2026, 12, 18))
    sn.tell_owner_plan(db, page.id, messages_added=500)
    assert _mine(db, page, "plan_assigned")[0].details["Until"] == "18 Dec 2026"
    assert _mine(db, page, "messages_topped_up")[0].title == "500 messages added"
    acc = models.PageAccount(page_id=page.id, subscription_state=SubscriptionState.ACTIVE, bundle_pack_name="Gold",
                             server_paid_until=datetime.utcnow() + timedelta(days=1), messages_total_granted=1000,
                             messages_remaining=900)
    db.add(acc)
    db.commit()
    sn.check(db, acc, page)
    ending = _mine(db, page, "subscription_ending")
    assert len(ending) == 1 and ending[0].link == "/page/subscription" and ending[0].title == "Plan ends soon"
    acc.server_paid_until = datetime.utcnow() + timedelta(days=30)
    db.commit()
    sn.check(db, acc, page)
    db.refresh(ending[0])
    assert ending[0].resolved_at is not None


def test_deletion_request_decisions(world):
    db, page = world["db"], world["page"]
    row = drs.request(db, page.id)
    drs.reject(db, row.id, "sa@x", "Unpaid invoice")
    rej = _mine(db, page, "account_deletion_rejected")[0]
    assert rej.body == "Reason: Unpaid invoice" and rej.link == "/page/privacy-data"
    row = drs.request(db, page.id)
    drs.approve(db, row.id, "sa@x")
    assert _mine(db, page, "account_deletion_approved")[0].details["Valid until"]
    assert all(n.recipient_page_id == page.id for n in _mine(db, page))
    assert ns.page_owner(page.id) == ("page", page.id)
