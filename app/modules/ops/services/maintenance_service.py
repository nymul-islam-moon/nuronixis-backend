"""Maintenance (Console → System → Schedulers): one hourly job that runs every cleanup step in turn.

Each step has its next due time in Redis (scheduler_state). Code that creates new work (a customer message, a
deletion request, a new plan…) marks the step due; a step whose time has not come is skipped without touching
the database, so a quiet hour costs a few Redis reads and no database work.

  per item   page deletions, subscriptions, stuck products, Bot Tester data
             Each item commits on its own: a failure never undoes another Page's finished deletion (which also
             removed files and Redis data). They run first, so their commits never carry the light steps' work.
  light      customer data, Test Lab logs, table retention
             All share ONE commit at the end. Each runs in a savepoint, so a failing step is undone alone.
  files      system logs: the log files, every hour, no database work.

After a step has run, its next due time is read from Postgres (one small MIN query) and stored in Redis. If the
due list is ever lost (Redis emptied), it is recalculated from Postgres before the run, so nothing is missed.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.integrations import scheduler_state as state

logger = logging.getLogger(__name__)

TABLE_RETENTION_EVERY = timedelta(days=1)


def _page_deletions(db: Session) -> dict:
    from app.modules.pages.services import deletion_request_service
    return {"pages_removed": deletion_request_service.run_due(db)}


def _page_deletions_next(db: Session):
    from app.modules.pages.services import deletion_request_service
    return deletion_request_service.next_due(db)


def _subscriptions(db: Session) -> dict:
    from app.modules.billing.services import subscription_lifecycle_service
    return subscription_lifecycle_service.sweep_lifecycle(db) or {}


def _subscriptions_next(db: Session):
    from app.modules.billing.services import subscription_lifecycle_service
    return subscription_lifecycle_service.next_due(db)


def _stuck_products(db: Session) -> dict:
    from app.modules.catalog.services import enrichment_reaper
    return enrichment_reaper.reap_stale_processing() or {}


def _stuck_products_next(db: Session):
    from app.modules.catalog.services import enrichment_reaper
    return enrichment_reaper.next_due()


def _tester_data(db: Session) -> dict:
    from app.modules.bot.services import tester_service
    return tester_service.purge(db) or {}


def _tester_data_next(db: Session):
    from app.modules.bot.services import tester_service
    return tester_service.next_due(db)


def _customer_data(db: Session) -> dict:
    from app.modules.bot.services import customer_cleanup
    return customer_cleanup.run(db)


def _customer_data_next(db: Session):
    from app.modules.bot.services import customer_cleanup
    return customer_cleanup.next_due(db)


def _test_lab_logs(db: Session) -> dict:
    from app.modules.ops.services import test_lab
    return {"files_removed": test_lab.purge_expired(db, commit=False)}   # Maintenance commits once


def _test_lab_logs_next(db: Session):
    from app.modules.ops.services import test_lab
    return test_lab.next_log_expiry(db)


def _table_retention(db: Session) -> dict:
    from app.modules.ops.services import log_maintenance
    return log_maintenance.prune_tables(db)


def _table_retention_next(db: Session):
    return datetime.utcnow() + TABLE_RETENTION_EVERY


def _order_export(db: Session) -> dict:
    """Safety net: the export is normally started by its own queue job at its exact time. This runs it if that job
    was lost (a lock stops two runs at once)."""
    from app.modules.ops.services import scheduler_service
    out = scheduler_service.run(db, scheduler_service.ORDER_EXPORT, True)
    return {"status": out["status"]} if out else {"skipped": "already running"}


def _order_export_next(db: Session):
    from app.modules.ops.services import scheduler_service
    return scheduler_service.next_export_at(db)


def _system_logs(db: Session) -> dict:
    from app.modules.ops.services import log_maintenance
    out = log_maintenance.run_files(db)
    return {"freed_bytes": out.get("freed_bytes", 0), "warnings": out.get("warnings") or []}


# Run order: per-item steps first, then the light steps (one commit), then the files.
STEPS = [
    {"key": state.PAGE_DELETIONS, "title": "Page deletions", "kind": "per_item", "run": _page_deletions,
     "next_due": _page_deletions_next,
     "description": "Removes every Page whose owner asked to delete it, with all of its data."},
    {"key": state.SUBSCRIPTIONS, "title": "Subscriptions", "kind": "per_item", "run": _subscriptions,
     "next_due": _subscriptions_next,
     "description": "Pages whose plan has ended go into the grace period; Pages past it are deleted."},
    {"key": state.STUCK_PRODUCTS, "title": "Stuck products", "kind": "per_item", "run": _stuck_products,
     "next_due": _stuck_products_next,
     "description": "Products stuck in \"processing\" (a lost enrichment) are marked failed, so they can be retried."},
    {"key": state.TESTER_DATA, "title": "Bot Tester data", "kind": "per_item", "run": _tester_data,
     "next_due": _tester_data_next,
     "description": "Deletes Bot Tester customers' data (sessions, carts, test orders) older than 24 hours."},
    {"key": state.CUSTOMER_DATA, "title": "Customer data", "kind": "light", "run": _customer_data,
     "next_due": _customer_data_next,
     "description": "24 hours after a customer's last message: cart, session, webhook records and ended waits "
                    "are deleted. Orders are kept."},
    {"key": state.TEST_LAB_LOGS, "title": "Test Lab logs", "kind": "light", "run": _test_lab_logs,
     "next_due": _test_lab_logs_next, "description": "Test Lab run logs go 1 hour after the run."},
    {"key": state.TABLE_RETENTION, "title": "Table retention", "kind": "light", "run": _table_retention,
     "next_due": _table_retention_next,
     "description": "Once a day: grouped errors after 7 days, the token audit log after 30 days."},
    {"key": state.ORDER_EXPORT, "title": "Order export (safety net)", "kind": "per_item", "run": _order_export,
     "next_due": _order_export_next,
     "description": "The order export starts from its own queue job at its exact time; this runs it only if "
                    "that job was lost."},
    {"key": "system_logs", "title": "System logs", "kind": "files", "run": _system_logs, "next_due": None,
     "description": "Every hour: log files keep the last 12 hours within the disk budget."},
]
STEP_BY_KEY = {s["key"]: s for s in STEPS}


def _ts(dt: datetime | None) -> float | None:
    return dt.replace(tzinfo=timezone.utc).timestamp() if dt is not None else None


def recompute_due(db: Session) -> dict[str, float | None]:
    """Read every step's next due time from Postgres and store it in Redis (worker start, or Redis was emptied)."""
    out = {}
    for step in STEPS:
        if step["next_due"] is None:
            continue
        when = datetime.utcnow() if step["key"] == state.TABLE_RETENTION else step["next_due"](db)
        out[step["key"]] = _ts(when)
        state.set_due(step["key"], out[step["key"]])
    state.mark_due_list_ready()
    db.rollback()                       # reads only: end the transaction they opened
    return out


def recompute_due_on_start() -> None:
    """Worker start: rebuild the due list once (two workers starting together do it once, thanks to the lock)."""
    from app.core.database import SessionLocal
    token = state.acquire("due-recompute", 300)
    if token is None:
        return
    db = SessionLocal()
    try:
        recompute_due(db)
    except Exception:  # noqa: BLE001 — the first Maintenance run rebuilds it if this fails
        logger.exception("[MAINTENANCE] could not rebuild the due list at start")
    finally:
        db.close()
        state.release("due-recompute", token)


def run_exact(db: Session) -> dict:
    """Only the steps that run at their exact time (Page deletions, subscriptions), when they are due."""
    return run(db, only=set(state.EXACT_STEPS))


def run(db: Session, only: set[str] | None = None) -> dict:
    """One Maintenance run. `only` limits it to those steps (the exact-time run). Returns
    {"steps": {key: result}, "failed_steps": [...]}."""
    if not state.has_due_list():
        logger.warning("[MAINTENANCE] due list missing in Redis: recalculating from the database")
        recompute_due(db)
    now = datetime.utcnow()
    due = state.due_steps(_ts(now))
    results: dict[str, dict] = {}
    ran: list[str] = []
    failed: list[str] = []

    for step in STEPS:
        key = step["key"]
        if only is not None and key not in only:
            continue
        if step["kind"] != "files" and key not in due:
            results[key] = {"status": "skipped"}
            continue
        try:
            if step["kind"] == "light":
                if not db.in_transaction():
                    db.begin()                          # the outer transaction, committed once after all steps
                with db.begin_nested():                 # a failing step is undone alone
                    out = step["run"](db) or {}
            else:
                out = step["run"](db) or {}
            results[key] = {"status": "ok", **out}
        except Exception as exc:  # noqa: BLE001 — one failing step must not stop the others
            if step["kind"] != "light":
                db.rollback()
            logger.exception("[MAINTENANCE] step %s failed", key)
            results[key] = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:300]}
            failed.append(key)
            continue                                    # stays due: the next run tries it again
        if step["next_due"] is not None:
            ran.append(key)

    db.commit()                                         # the one commit of the light steps

    for key in ran:                                     # next due times: reads only, for the steps that ran
        try:
            state.set_due(key, _ts(STEP_BY_KEY[key]["next_due"](db)))
        except Exception:  # noqa: BLE001 — keep it due now; the next run reads it again
            logger.exception("[MAINTENANCE] next due time of %s", key)
    db.rollback()
    return {"steps": results, "failed_steps": failed}


def steps_overview() -> list[dict]:
    """For the panel: every step with its next due time (from Redis, no database)."""
    due = state.all_due()
    out = []
    for step in STEPS:
        ts = due.get(step["key"])
        nxt = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z") if ts else None
        out.append({"key": step["key"], "title": step["title"], "description": step["description"],
                    "next_due_at": None if step["kind"] == "files" else nxt,
                    "every_hour": step["kind"] == "files"})
    return out
