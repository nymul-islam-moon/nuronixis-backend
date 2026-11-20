"""Every schedule of the system (Console → System → Schedulers).

Two kinds:
  daily  the super admin sets the time (Bangladesh time) and the settings; a tick every minute (ARQ cron)
         starts the jobs that are due, so a new time applies without a restart (the order export).
  auto   fixed system timing (an ARQ cron per job, see worker_settings); shown with when it runs and its last
         run. Both kinds have "Run now".
A job never runs twice at the same time (a claimed row; a run older than STALE_AFTER counts as dead). Every run
records its time, status and a short summary.

RETENTION lists the data that is deleted by itself after a time limit (no job needed), for the panel.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app import models
from app.core.http_errors import bad_request
from app.modules.ops.repositories import scheduler_repo as repo

logger = logging.getLogger(__name__)

BD_OFFSET = timedelta(hours=6)            # Bangladesh time, no daylight saving
STALE_AFTER = timedelta(hours=2)
ORDER_EXPORT = "order_export"


def _run_order_export(db: Session, options: dict) -> dict:
    from app.modules.customers.services import order_sheet_export
    return order_sheet_export.run(db, options)


def _run_customer_cleanup(db: Session, options: dict) -> dict:
    from app.modules.bot.services import customer_cleanup
    return customer_cleanup.run(db, options)


def _run_tester_cleanup(db: Session, options: dict) -> dict:
    from app.modules.bot.services import tester_service
    return tester_service.purge(db) or {}


def _run_subscription_check(db: Session, options: dict) -> dict:
    from app.modules.billing.services import subscription_lifecycle_service
    return subscription_lifecycle_service.sweep_lifecycle(db) or {}


def _run_stuck_products(db: Session, options: dict) -> dict:
    from app.modules.catalog.services import enrichment_reaper
    return enrichment_reaper.reap_stale_processing() or {}


def _run_log_cleanup(db: Session, options: dict) -> dict:
    from app.modules.ops.services import log_maintenance, test_lab
    out = log_maintenance.run(db) or {}
    return {"freed_bytes": out.get("freed_bytes", 0), "warnings": out.get("warnings") or [],
            "test_lab_logs_removed": test_lab.purge_expired(db)}


# key → title, what it does, its settings {name: (label, default, min, max, unit)}, the function.
# auto jobs: "every" = (minutes,) or "hourly" = minute or "daily_utc" = (hour, minute) — the ARQ cron in
# worker_settings uses the same values (AUTO_CRON below).
JOBS = {
    ORDER_EXPORT: {
        "kind": "daily",
        "title": "Order export",
        "description": "Every order (confirmed, unconfirmed, preorder, cancelled) goes to its Page's Google Sheet "
                       "and leaves the system; each customer's name, phone and address go to the super admin's "
                       "Customers sheet.",
        "default_time": "00:00",
        "options": {
            "keep_unconnected_days": ("Keep orders of Pages without a Google Sheet", 2, 1, 30, "days"),
            "fetched_hold_hours": ("Orders fetched back from a sheet stay at least", 24, 1, 72, "hours"),
        },
        "run": _run_order_export,
    },
    "customer_cleanup": {
        "kind": "auto", "hourly": 13, "title": "Customer data cleanup",
        "description": "Meta lets the Page reply only within 24 hours of a customer's last message, so 24 hours "
                       "after it everything about the customer is deleted: cart and session, webhook records "
                       "(with the message text) and ended waits. Orders are kept. Customers who wrote within "
                       "24 hours are never touched.",
        "run": _run_customer_cleanup,
    },
    "tester_cleanup": {
        "kind": "auto", "hourly": 23, "title": "Bot Tester cleanup",
        "description": "Deletes Bot Tester customers' data (sessions, carts, test orders) older than 24 hours.",
        "run": _run_tester_cleanup,
    },
    "subscription_check": {
        "kind": "auto", "daily_utc": (0, 17), "title": "Subscription check",
        "description": "Pages whose plan has ended go into the grace period (bot silent); Pages past the grace "
                       "period are deleted.",
        "run": _run_subscription_check,
    },
    "stuck_products": {
        "kind": "auto", "every": 15, "title": "Stuck products",
        "description": "Products stuck in \"processing\" (a lost enrichment) are marked failed, so they show "
                       "in the failed list and can be retried.",
        "run": _run_stuck_products,
    },
    "log_cleanup": {
        "kind": "auto", "every": 10, "title": "Log cleanup",
        "description": "System logs keep the last 12 hours within the disk budget; Test Lab run logs go after "
                       "1 hour; grouped errors after 7 days; the token audit log after 30 days.",
        "run": _run_log_cleanup,
    },
}

# Data deleted by itself after a time limit (no job needed): shown in the panel.
RETENTION = [
    {"key": "customer_messages", "title": "Customer messages and rules",
     "rule": "24 hours after the customer's last message",
     "detail": "Messages screen (customer, bot and your messages), the bot's memory, Slow replies, Stop "
               "replies and Waiting for you. A new message from the customer starts the 24 hours again."},
    {"key": "stop_replies", "title": "Stop replies", "rule": "10 minutes after your last message",
     "detail": "The bot stays quiet while you are writing to a customer."},
    {"key": "tester", "title": "Bot Tester data", "rule": "24 hours", "detail": "Test customers' sessions and orders."},
    {"key": "system_logs", "title": "System logs", "rule": "12 hours", "detail": "Kept within the disk budget."},
    {"key": "errors", "title": "Grouped errors", "rule": "7 days", "detail": "System Monitor → Errors."},
    {"key": "token_audit", "title": "Token audit log", "rule": "30 days", "detail": "Who used which access token."},
]

AUTO_KEYS = [k for k, j in JOBS.items() if j.get("kind") == "auto"]


def schedule_text(job: dict) -> str:
    if "every" in job:
        return f"Every {job['every']} minutes"
    if "hourly" in job:
        return f"Every hour at minute {job['hourly']:02d}"
    if "daily_utc" in job:
        h, m = job["daily_utc"]
        bd = (datetime(2000, 1, 1, h, m) + BD_OFFSET)
        return f"Every day at {bd:%H:%M} (Bangladesh time)"
    return f"Every day at {job.get('default_time', '00:00')} (Bangladesh time)"


def next_auto_run(job: dict, now: datetime) -> datetime:
    """The next UTC moment an auto job's cron fires."""
    base = now.replace(second=0, microsecond=0)
    if "every" in job:
        step = job["every"]
        minute = (base.minute // step + 1) * step
        return base.replace(minute=0) + timedelta(minutes=minute)
    if "hourly" in job:
        at = base.replace(minute=job["hourly"])
        return at if at > now else at + timedelta(hours=1)
    h, m = job["daily_utc"]
    at = base.replace(hour=h, minute=m)
    return at if at > now else at + timedelta(days=1)


def AUTO_CRON(key: str) -> dict:
    """The ARQ cron arguments for an auto job (worker_settings)."""
    job = JOBS[key]
    if "every" in job:
        return {"minute": set(range(0, 60, job["every"]))}
    if "hourly" in job:
        return {"minute": {job["hourly"]}}
    h, m = job["daily_utc"]
    return {"hour": {h}, "minute": {m}}


def _defaults(key: str) -> dict:
    return {name: spec[1] for name, spec in JOBS[key].get("options", {}).items()}


def next_run_after(daily_time: str, now: datetime) -> datetime:
    """The next UTC moment the clock in Bangladesh shows daily_time (strictly after now)."""
    hh, mm = (int(x) for x in daily_time.split(":"))
    local = now + BD_OFFSET
    at = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if at <= local:
        at += timedelta(days=1)
    return at - BD_OFFSET


def _row(db: Session, key: str) -> models.ScheduledJob:
    if key not in JOBS:
        raise bad_request("Unknown scheduled job.", 404)
    row = repo.get(db, key)
    if row is None:
        job = JOBS[key]
        t = job.get("default_time", "00:00")
        nxt = next_auto_run(job, datetime.utcnow()) if job["kind"] == "auto" else next_run_after(t, datetime.utcnow())
        row = models.ScheduledJob(key=key, daily_time=t, options=_defaults(key), next_run_at=nxt)
        repo.add(db, row)
        db.commit()
    return row


def options(db: Session, key: str) -> dict:
    return {**_defaults(key), **(_row(db, key).options or {})}


def describe(db: Session, key: str) -> dict:
    return serialize(_row(db, key))


def serialize(row: models.ScheduledJob) -> dict:
    def iso(d):
        return d.isoformat() + "Z" if d else None
    job = JOBS[row.key]
    values = {**_defaults(row.key), **(row.options or {})}
    auto = job["kind"] == "auto"
    next_at = next_auto_run(job, datetime.utcnow()) if auto else row.next_run_at
    return {"key": row.key, "kind": job["kind"], "title": job["title"], "description": job["description"],
            "schedule": schedule_text(job), "editable": not auto,
            "daily_time": None if auto else row.daily_time, "timezone": "Bangladesh time (UTC+6)",
            "options": [{"name": n, "label": s[0], "value": values[n], "min": s[2], "max": s[3], "unit": s[4]}
                        for n, s in job.get("options", {}).items()],
            "next_run_at": iso(next_at), "running": row.running_since is not None,
            "running_since": iso(row.running_since), "last_run_at": iso(row.last_run_at),
            "last_status": row.last_status, "last_summary": row.last_summary or {}}


def list_jobs(db: Session) -> list[dict]:
    return [serialize(_row(db, key)) for key in JOBS]


def retention() -> list[dict]:
    """The time limits, with the live number of customer conversations kept now and the next one to go."""
    from app.integrations import live_inbox
    live = live_inbox.conversations_summary()
    out = []
    for item in RETENTION:
        row = dict(item)
        if item["key"] == "customer_messages":
            row["conversations"] = live["conversations"]
            row["next_expiry_at"] = (datetime.utcfromtimestamp(live["next_expiry"]).isoformat() + "Z"
                                     if live["next_expiry"] else None)
        out.append(row)
    return out


_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def update(db: Session, key: str, new_time: str | None, new_options: dict | None) -> dict:
    row = _row(db, key)
    if JOBS[key]["kind"] == "auto":
        raise bad_request("This job runs on a fixed system schedule; only Run now is available.")
    if new_time is not None:
        if not _TIME_RE.match(new_time):
            raise bad_request("Time must be HH:MM (24-hour), like 00:00 or 13:30.")
        row.daily_time = new_time
        row.next_run_at = next_run_after(new_time, datetime.utcnow())
    if new_options:
        specs = JOBS[key]["options"]
        merged = {**_defaults(key), **(row.options or {})}
        for name, value in new_options.items():
            if name not in specs:
                raise bad_request(f"Unknown setting: {name}.")
            label, _d, lo, hi, unit = specs[name]
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise bad_request(f"{label}: enter a whole number.")
            if not lo <= value <= hi:
                raise bad_request(f"{label}: choose {lo} to {hi} {unit}.")
            merged[name] = value
        row.options = merged
    db.commit()
    return serialize(row)


def run(db: Session, key: str, scheduled: bool) -> dict | None:
    """Run the job now if nobody else is running it. scheduled=True also moves next_run_at to tomorrow."""
    row = _row(db, key)
    now = datetime.utcnow()
    if not repo.claim(db, key, now, now - STALE_AFTER):
        logger.info("[SCHEDULER] %s already running", key)
        return None
    if scheduled:
        job = JOBS[key]
        row.next_run_at = next_auto_run(job, now) if job["kind"] == "auto" else next_run_after(row.daily_time, now)
        db.commit()
    status, summary = "ok", {}
    try:
        summary = JOBS[key]["run"](db, options(db, key)) or {}
        if summary.get("failed_pages") or summary.get("customers_error"):
            status = "partial"
    except Exception as exc:  # noqa: BLE001 — a failed run is shown in the panel; the next run tries again
        db.rollback()
        logger.exception("[SCHEDULER] %s failed", key)
        status, summary = "failed", {"error": f"{type(exc).__name__}: {exc}"[:300]}
    row = _row(db, key)
    row.running_since, row.last_run_at, row.last_status, row.last_summary = None, datetime.utcnow(), status, summary
    db.commit()
    logger.info("[SCHEDULER] %s finished: %s %s", key, status, summary)
    return serialize(row)


def tick(db: Session) -> list[str]:
    """Start every job whose time has come. Returns the keys that ran."""
    for key in JOBS:
        _row(db, key)                       # a new job gets its row (and first next_run_at)
    ran = []
    for key in repo.due_keys(db, datetime.utcnow()):
        if key in JOBS and JOBS[key]["kind"] == "daily" and run(db, key, scheduled=True) is not None:
            ran.append(key)
    return ran


# ── ARQ entry points ────────────────────────────────────────────────────────────────

def _with_db(fn, *args):
    from app.core.database import SessionLocal
    db = SessionLocal()
    try:
        return fn(db, *args)
    finally:
        db.close()


async def scheduler_tick_task(ctx: dict) -> None:
    import asyncio
    await asyncio.to_thread(_with_db, tick)


async def run_scheduled_job_task(ctx: dict, key: str) -> None:
    import asyncio
    await asyncio.to_thread(_with_db, run, key, False)


def _auto_task(key: str):
    """One ARQ cron coroutine per auto job (each needs its own name for ARQ's job id)."""
    async def task(ctx: dict) -> None:
        import asyncio
        await asyncio.to_thread(_with_db, run, key, True)
    task.__name__ = task.__qualname__ = f"auto_{key}_task"
    return task


AUTO_TASKS = {key: _auto_task(key) for key in AUTO_KEYS}
