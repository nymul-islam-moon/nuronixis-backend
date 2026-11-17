"""New orders and customers waiting for a human reach the Page owner."""
import uuid
from decimal import Decimal

import pytest

try:
    from app import models
    from app.core.database import SessionLocal
    from app.modules.bot.services import owner_notices
    from app.modules.customers.services import flag_service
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
    page = models.Page(page_username=f"oh{tag}", page_password_hash="x", page_name=f"Orders {tag}")
    db.add(page)
    db.commit()
    yield dict(db=db, page=page, tag=tag)
    db.rollback()
    db.query(models.AdminNotification).filter(models.AdminNotification.recipient_page_id == page.id).delete()
    db.query(models.FlaggedCustomer).filter_by(page_id=page.id).delete()
    db.query(models.OrderGroup).filter_by(page_id=page.id).delete()
    db.delete(db.get(models.Page, page.id))
    db.commit()
    db.close()


def _mine(db, page, kind):
    return db.query(models.AdminNotification).filter_by(recipient_page_id=page.id, kind=kind).all()


def test_a_new_order_is_announced(world):
    db, page = world["db"], world["page"]
    g = models.OrderGroup(page_id=page.id, psid="p1", order_code=f"N{world['tag'][:6]}", customer_name="Rahima",
                          customer_phone="01711111111", subtotal=Decimal("900"), delivery_charge=Decimal("60"),
                          total_price=Decimal("960"), payment_method="bkash", transaction_id=f"T{world['tag']}")
    db.add(g)
    db.commit()
    owner_notices.new_order(db, page, g)
    n = _mine(db, page, "order_new")[0]
    assert n.title == f"New order {g.order_code}" and "Rahima · ৳960" in n.body and n.link == "/shop/orders"
    assert n.details["Phone"] == "01711111111" and n.category == "orders"


def test_a_waiting_customer_is_announced_once_and_done_resolves_it(world):
    db, page = world["db"], world["page"]
    assert flag_service.start_handoff(db, page.id, "psid-1", "asked for a human", "Can I talk to someone?")
    flag_service.start_handoff(db, page.id, "psid-1", "asked again", "Hello?")      # still waiting: no second line
    rows = _mine(db, page, "customer_waiting")
    assert len(rows) == 1 and rows[0].severity == "warning" and rows[0].link == "/shop/waiting"
    assert rows[0].body == "Last message: Can I talk to someone?"
    hid = db.query(models.FlaggedCustomer).filter_by(page_id=page.id, psid="psid-1").one().id
    assert flag_service.finish_handoff(db, page.id, hid)
    db.refresh(rows[0])
    assert rows[0].resolved_at is not None and rows[0].details["Outcome"] == "Done"
