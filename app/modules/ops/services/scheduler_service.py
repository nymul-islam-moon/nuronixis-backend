"""Scheduled jobs the super admin controls (Console → System → Schedulers).

Each job runs once a day at its daily time (Bangladesh time) and has its own settings. A tick every minute
(ARQ cron) starts the jobs that are due, so a new time applies without a restart; "Run now" starts one at
once. A job never runs twice at the same time (a claimed row; a run older than STALE_AFTER counts as dead).

Jobs today: the order export (orders → Google Sheets). More system jobs can be added to JOBS.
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


# key → title, what it does, its settings {name: (label, default, min, max, unit)}, the function
JOBS = {
    ORDER_EXPORT: {
        "title": "Order export",
        "description": "Every order (confirmed, unconfirmed, preorder, cancelled) goes to its Page's Google Sheet "
                       "and leaves the system; each customer's name, phone and address go to the super admin's "
                       "Customers sheet.",
        "default_time": "00:00",
        "options": {
            "keep_unconnected_days": ("Keep orders of Pages without a Google Sheet", 2, 1, 30, "days"),
            "fetched_hold_hours": ("Orders fetched back from a sheet stay at least", 24, 1, 72, "hours"),
            "fetch_every_hours": ("A shop owner may fetch from the sheet once every", 24, 1, 72, "hours"),
        },
        "run": _run_order_export,
    },
}


def _defaults(key: str) -> dict:
    return {name: spec[1] for name, spec in JOBS[key]["options"].items()}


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
        t = JOBS[key]["default_time"]
        row = models.ScheduledJob(key=key, daily_time=t, options=_defaults(key),
                                  next_run_at=next_run_after(t, datetime.utcnow()))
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
    return {"key": row.key, "title": job["title"], "description": job["description"],
            "daily_time": row.daily_time, "timezone": "Bangladesh time (UTC+6)",
            "options": [{"name": n, "label": s[0], "value": values[n], "min": s[2], "max": s[3], "unit": s[4]}
                        for n, s in job["options"].items()],
            "next_run_at": iso(row.next_run_at), "running": row.running_since is not None,
            "running_since": iso(row.running_since), "last_run_at": iso(row.last_run_at),
            "last_status": row.last_status, "last_summary": row.last_summary or {}}


def list_jobs(db: Session) -> list[dict]:
    return [serialize(_row(db, key)) for key in JOBS]


_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def update(db: Session, key: str, new_time: str | None, new_options: dict | None) -> dict:
    row = _row(db, key)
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
        row.next_run_at = next_run_after(row.daily_time, now)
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
        if key in JOBS and run(db, key, scheduled=True) is not None:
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
