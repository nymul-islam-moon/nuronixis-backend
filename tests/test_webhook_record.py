"""The webhook record is written once, when the message has been handled: nothing on arrival, one statement and
one commit at the end, and a row left open by the older insert-then-update flow is updated, not duplicated."""
import asyncio
import json
import uuid
from datetime import datetime

import pytest

try:
    from sqlalchemy import event

    from app import models
    from app.core.database import SessionLocal, engine
    from app.integrations import scheduler_state as st
    from app.modules.bot.services import webhook_service as ws, webhook_worker as ww
    with SessionLocal() as _db:
        _db.execute(models.WebhookEvent.__table__.select().limit(1))
    st._r().ping()
    OK = True
except Exception:  # noqa: BLE001
    OK = False

pytestmark = pytest.mark.skipif(not OK, reason="needs the local test database and Redis")


class _Counter:
    """Counts the statements that touch webhook_events and the real database commits."""
    def __init__(self):
        self.statements, self.commits = [], 0

    def __enter__(self):
        event.listen(engine, "before_cursor_execute", self._sql)
        event.listen(engine, "commit", self._commit)
        return self

    def __exit__(self, *exc):
        event.remove(engine, "before_cursor_execute", self._sql)
        event.remove(engine, "commit", self._commit)

    def _sql(self, conn, cursor, statement, params, context, executemany):
        if "webhook_events" in statement:
            self.statements.append(statement.strip().split()[0].upper())

    def _commit(self, conn):
        self.commits += 1


@pytest.fixture()
def page_ids():
    """A Meta page id used by the test rows; every row of it is removed afterwards."""
    meta_id = f"wr{uuid.uuid4().hex[:10]}"
    yield meta_id
    db = SessionLocal()
    db.query(models.WebhookEvent).filter(models.WebhookEvent.page_id == meta_id).delete()
    db.query(models.Page).filter(models.Page.meta_page_id == meta_id).delete()
    db.commit()
    db.close()


def _rows(meta_id):
    db = SessionLocal()
    try:
        return db.query(models.WebhookEvent).filter(models.WebhookEvent.page_id == meta_id).all()
    finally:
        db.close()


def _payload(meta_id, mid="m1", psid="cust-1", text="hello"):
    return json.dumps({"object": "page", "entry": [{"id": meta_id, "messaging": [
        {"sender": {"id": psid}, "message": {"mid": mid, "text": text}}]}]}).encode()


def test_a_message_that_arrives_writes_nothing_to_the_database(page_ids):
    db = SessionLocal()
    try:
        with _Counter() as c:
            out = ws.process_webhook_payload(db, _payload(page_ids), signature_valid=True)
        assert c.statements == [] and c.commits == 0                   # nothing on arrival
        event_id = out["event_ids"]["m1"]                              # but it gets its id
        uuid.UUID(event_id)
        assert _rows(page_ids) == []
    finally:
        db.close()


def test_the_final_record_is_one_statement_and_one_commit(page_ids):
    db = SessionLocal()
    try:
        eid = uuid.uuid4()
        with _Counter() as c:
            ws.record_webhook_events(db, [{"id": eid, "page_id": page_ids, "event_type": "message",
                                           "sender_psid": "cust-1", "status": "processed"}])
        assert c.statements == ["INSERT"] and c.commits == 1
        row = _rows(page_ids)[0]
        assert row.id == eid and row.status == "processed" and row.sender_psid == "cust-1"
        assert row.processed_at is not None and row.signature_valid is True
    finally:
        db.close()


def test_a_batch_of_records_is_also_one_statement_and_one_commit(page_ids):
    db = SessionLocal()
    try:
        rows = [{"id": uuid.uuid4(), "page_id": page_ids, "event_type": "message", "sender_psid": f"c{i}",
                 "status": "failed", "error_message": "dropped"} for i in range(5)]
        with _Counter() as c:
            ws.record_webhook_events(db, rows)
        assert c.statements == ["INSERT"] and c.commits == 1
        assert len(_rows(page_ids)) == 5
    finally:
        db.close()


def test_a_row_left_open_by_the_older_flow_is_updated_not_duplicated(page_ids):
    db = SessionLocal()
    try:
        eid = uuid.uuid4()
        db.add(models.WebhookEvent(id=eid, page_id=page_ids, event_type="message", sender_psid="cust-1",
                                   status="processing", signature_valid=True))
        db.commit()                                                    # what the old receive-time insert made
        ws.record_webhook_events(db, [{"id": eid, "page_id": page_ids, "event_type": "message",
                                       "sender_psid": "cust-1", "status": "failed", "error_message": "boom"}])
        rows = _rows(page_ids)
        assert len(rows) == 1 and rows[0].status == "failed" and rows[0].error_message == "boom"
        ws.record_webhook_events(db, [{"id": eid, "page_id": page_ids, "event_type": "message",
                                       "sender_psid": "cust-1", "status": "processed"}])
        assert _rows(page_ids)[0].error_message == "boom"              # a later write without an error keeps it
    finally:
        db.close()


def test_the_worker_saves_the_record_once_when_the_message_ends(page_ids):
    eid = str(uuid.uuid4())
    with _Counter() as c:
        asyncio.run(ww._close_audit_row(eid, page_ids, "cust-9", "processed", None))
    assert c.statements == ["INSERT"] and c.commits == 1
    row = _rows(page_ids)[0]
    assert str(row.id) == eid and row.sender_psid == "cust-9" and row.status == "processed"


def test_a_combined_message_has_no_record(page_ids):
    with _Counter() as c:
        asyncio.run(ww._close_audit_row(None, page_ids, "cust-9", "processed", None))
    assert c.statements == [] and c.commits == 0


def test_saving_a_record_tells_maintenance_when_customer_data_is_due(page_ids):
    db = SessionLocal()
    try:
        st._r().delete("nuronixis:sched:due")
        ws.record_webhook_events(db, [{"id": uuid.uuid4(), "page_id": page_ids, "event_type": "message",
                                       "sender_psid": "c", "status": "processed"}])
        due = st.all_due()[st.CUSTOMER_DATA]
        now = datetime.utcnow().timestamp()
        assert now + 23 * 3600 < due <= now + 25 * 3600                # 24 h after the record
    finally:
        db.close()
