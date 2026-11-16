"""Products waiting for review: one line per Page for the super admin, counted down and resolved as they are reviewed."""
import uuid

import pytest

try:
    from app import models
    from app.constants import ReviewStatus
    from app.core.database import SessionLocal
    from app.modules.catalog.services import review_notices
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
    page = models.Page(page_username=f"rv{tag}", page_password_hash="x", page_name=f"Review {tag}")
    db.add(page)
    db.commit()
    yield dict(db=db, page=page, tag=tag)
    db.rollback()
    db.query(models.AdminNotification).filter(models.AdminNotification.page_id == page.id).delete()
    db.query(models.Product).filter_by(page_id=page.id).delete()
    db.delete(db.get(models.Page, page.id))
    db.commit()
    db.close()


def _product(db, page, i, status=ReviewStatus.SUBMITTED):
    p = models.Product(page_id=page.id, product_name=f"Item {i}", price=100, review_status=status)
    db.add(p)
    db.commit()
    return p


def _line(db, page):
    return db.query(models.AdminNotification).filter_by(dedupe_key=f"review:{page.id}").one_or_none()


def test_waiting_count_goes_up_and_down_then_resolves(world):
    db, page = world["db"], world["page"]
    a, b = _product(db, page, 1), _product(db, page, 2)
    review_notices.refresh(db, page.id, submitted_now=True)
    n = _line(db, page)
    assert n.title.endswith("2 products waiting for review") and n.category == "products" and n.link == "/admin/product-uploads"
    n.read_at = n.created_at
    db.commit()
    _product(db, page, 3)
    review_notices.refresh(db, page.id, submitted_now=True)                 # more arrive: unread again, ×2
    db.refresh(n)
    assert "3 products" in n.title and n.occurrences == 2 and n.read_at is None
    a.review_status = ReviewStatus.PROCESSING                               # the admin approves one
    db.commit()
    review_notices.refresh(db, page.id)
    db.refresh(n)
    assert "2 products" in n.title and n.occurrences == 2                   # quiet: no new occurrence
    db.query(models.Product).filter_by(page_id=page.id).update({"review_status": ReviewStatus.REJECTED})
    db.commit()
    review_notices.refresh(db, page.id)
    db.refresh(n)
    assert n.resolved_at is not None and n.details["Outcome"] == "Reviewed"


def test_variants_waiting_count_as_one_product(world):
    db, page = world["db"], world["page"]
    for i in (1, 2, 3):
        v = _product(db, page, i)
        v.group_key = "rice"
    db.commit()
    review_notices.refresh(db, page.id, submitted_now=True)
    assert _line(db, page).title.endswith("1 product waiting for review")


def test_a_quiet_refresh_never_opens_a_line(world):
    db, page = world["db"], world["page"]
    _product(db, page, 1)
    review_notices.refresh(db, page.id)                                     # not a submit: nothing to say
    assert _line(db, page) is None
