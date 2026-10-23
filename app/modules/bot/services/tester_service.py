"""Bot Tester: run one message through the real Messenger pipeline as a test
customer, without Meta and without touching real customers (see tester_context),
and clean up the test customers' data afterwards."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app import models
from app.integrations import wishlist_cache
from app.modules.bot.services import tester_context
from app.shared import llm_cost_tracker

TEST_DATA_MAX_AGE = timedelta(hours=24)


async def run_message(page_id: uuid.UUID, text: str, conversation_id: str | None = None,
                      reset: bool = False) -> dict:
    """Send `text` as a test customer to the page. The same conversation_id keeps
    one session across calls ("rice", then "ACI"); reset=True starts it over."""
    from app.core.database import SessionLocal  # noqa: PLC0415
    from app.modules.bot.services.messenger import orchestrator  # noqa: PLC0415

    psid = tester_context.new_psid(conversation_id)
    if reset:
        db = SessionLocal()
        try:
            purge_psid(db, page_id, psid)
        finally:
            db.close()

    token = tester_context.start(page_id, psid)
    error = None
    try:
        event = {"sender": {"id": psid}, "message": {"mid": f"test-{uuid.uuid4().hex}", "text": text}}
        try:
            await orchestrator.process_messaging_event(event, tester_context.page_key(page_id))
        except Exception as exc:  # noqa: BLE001 — a failing run is a result, not a crash
            error = f"{type(exc).__name__}: {exc}"
            tester_context.trace("error", error=error)
        cost = llm_cost_tracker.get_llm_summary()
    finally:
        run = tester_context.stop(token)

    return {
        "conversation_id": psid[len(tester_context.TEST_PSID_PREFIX):],
        "reply": "\n\n".join(run.replies) if run and run.replies else None,
        "replies": run.replies if run else [],
        "trace": run.trace if run else [],
        "cost_usd": cost.get("cost_usd", 0.0),
        "llm_calls": [{"model": c["model"], "kind": c["kind"], "cost_usd": c["cost_usd"]}
                      for c in cost.get("llm_calls", [])],
        "error": error,
    }


def purge_psid(db: Session, page_id: uuid.UUID, psid: str) -> int:
    """Remove one test customer's data on one page."""
    if not tester_context.is_test_psid(psid):
        return 0
    n = (db.query(models.ConversationSession)
         .filter(models.ConversationSession.page_id == page_id, models.ConversationSession.psid == psid)
         .delete(synchronize_session=False))
    db.commit()
    wishlist_cache.invalidate(page_id, psid)
    return n


def purge(db: Session, older_than: timedelta | None = TEST_DATA_MAX_AGE, now: datetime | None = None) -> dict:
    """Delete test customers' data. `older_than=None` deletes all of it (the
    manual delete); the scheduled sweep passes the 24 h default. Only rows whose
    psid starts with the test prefix are ever touched."""
    like = tester_context.TEST_PSID_PREFIX + "%"
    cutoff = (now or datetime.utcnow()) - older_than if older_than is not None else None

    S = models.ConversationSession
    q = db.query(S).filter(S.psid.like(like))
    if cutoff is not None:
        q = q.filter(S.last_message_at < cutoff)
    sessions = q.all()
    for s in sessions:
        wishlist_cache.invalidate(s.page_id, s.psid)
    deleted_sessions = len(sessions)
    for s in sessions:
        db.delete(s)

    C = models.CustomerCheckoutInfo
    cq = db.query(C).filter(C.psid.like(like))
    deleted_checkout = cq.delete(synchronize_session=False)

    db.commit()
    return {"sessions_deleted": deleted_sessions, "checkout_info_deleted": deleted_checkout,
            "scope": "all test data" if cutoff is None else f"older than {older_than}"}
