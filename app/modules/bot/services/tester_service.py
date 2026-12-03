"""Bot Tester: run one message through the real Messenger pipeline as a test
customer, without Meta and without touching real customers (see tester_context),
and clean up the test customers' data afterwards."""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.integrations import scheduler_state

from app.integrations import chat_memory, wishlist_cache
from app.modules.bot.repositories import conversation_session_repo
from app.modules.bot.services import tester_context
from app.modules.customers.services import order_cleanup
from app.shared import llm_cost_tracker

TEST_DATA_MAX_AGE = timedelta(hours=24)


async def run_message(page_id: uuid.UUID, text: str, conversation_id: str | None = None,
                      reset: bool = False) -> dict:
    """Send `text` as a test customer to the page. The same conversation_id keeps
    one session across calls ("rice", then "ACI"); reset=True starts it over."""
    scheduler_state.mark_due_at(scheduler_state.TESTER_DATA, datetime.utcnow() + TEST_DATA_MAX_AGE)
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
    started = time.perf_counter()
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
        "latency_ms": int((time.perf_counter() - started) * 1000),
        "llm_calls": [{"model": c["model"], "kind": c["kind"], "prompt_tokens": c.get("prompt_tokens", 0),
                       "completion_tokens": c.get("completion_tokens", 0), "cost_usd": c["cost_usd"]}
                      for c in cost.get("llm_calls", [])],
        "error": error,
    }


def approve_test_order(db: Session, page, order_code: str) -> dict | None:
    """Approve a TEST customer's order the way the Page owner would, and return what the
    customer would be told. Nothing goes to Meta. A real customer's order is never found
    (only psids starting with the test prefix). None when there is no such test order."""
    from app.modules.customers.services import order_review  # noqa: PLC0415
    from app.modules.pages.services import order_notice  # noqa: PLC0415

    group = order_cleanup.find_test_order(db, page.id, order_code, tester_context.TEST_PSID_PREFIX + "%")
    if group is None:
        return None
    approved = []
    for section in list(group.sections):
        if section.status == "awaiting_admin_review":
            done = order_review.approve_for_page(db, section.id, page.id)
            if done is not None:
                approved.append(section.section)
    db.refresh(group)
    return {
        "order_code": group.order_code,
        "approved_sections": approved,
        "sections": [{"section": s.section, "status": getattr(s.status, "value", s.status)} for s in group.sections],
        "customer_message": order_notice.approved_notice(db, page, group) if approved else None,
        "note": "Test customer: nothing was sent to Meta.",
    }


def purge_psid(db: Session, page_id: uuid.UUID, psid: str) -> int:
    """Remove one test customer's data on one page."""
    if not tester_context.is_test_psid(psid):
        return 0
    n = conversation_session_repo.delete_for_psid(db, page_id, psid)
    db.commit()
    order_cleanup.delete_test_orders(db, psid, exact=True)   # its orders too, stock given back
    wishlist_cache.invalidate(page_id, psid)
    chat_memory.clear(page_id, psid)
    return n


def purge(db: Session, older_than: timedelta | None = TEST_DATA_MAX_AGE, now: datetime | None = None) -> dict:
    """Delete test customers' data. `older_than=None` deletes all of it (the
    manual delete); the scheduled sweep passes the 24 h default. Only rows whose
    psid starts with the test prefix are ever touched."""
    like = tester_context.TEST_PSID_PREFIX + "%"
    cutoff = (now or datetime.utcnow()) - older_than if older_than is not None else None

    sessions = conversation_session_repo.list_by_psid_like(db, like, cutoff)
    for sess in sessions:
        wishlist_cache.invalidate(sess.page_id, sess.psid)
        db.delete(sess)
    deleted_sessions = len(sessions)
    db.commit()
    orders = order_cleanup.delete_test_orders(db, like, cutoff)
    return {"sessions_deleted": deleted_sessions,
            "orders_deleted": orders["deleted"], "stock_released_units": orders["released_units"],
            "scope": "all test data" if cutoff is None else f"older than {older_than}"}


def next_due(db: Session) -> datetime | None:
    """When test data next becomes older than the limit (None when there is none)."""
    from app.modules.customers.services import order_cleanup
    like = tester_context.TEST_PSID_PREFIX + "%"
    times = [t for t in (conversation_session_repo.oldest_message_at(db, tester_context.TEST_PSID_PREFIX, True),
                         order_cleanup.oldest_test_order_at(db, like)) if t is not None]
    return min(times) + TEST_DATA_MAX_AGE if times else None
