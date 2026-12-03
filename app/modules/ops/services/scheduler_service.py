"""Every schedule of the system (Console → System → Schedulers).

Two kinds:
  daily  the super admin sets the time (Bangladesh time) and the settings (the order export). It runs from a
         one-time queue job set for that exact moment (no polling); a new time applies at once, and after every
         run the next one is queued. If that queue job is ever lost, the hourly Maintenance runs the export.
  auto   fixed system timing (an ARQ cron, see worker_settings): the hourly Maintenance job, which runs every
         cleanup step in turn (maintenance_service). Both kinds have "Run now".
A job never runs twice at the same time: a lock in Redis that ends by itself after STALE_AFTER. The last run
(time, status, summary) is kept in Redis for the panel and written to Postgres only when it failed, for a daily
job, or at most every DB_WRITE_EVERY for a quiet automatic job, so an hour with nothing to do writes nothing.

RETENTION lists the data outside Redis that is deleted by itself after a time limit; REDIS_TIMERS lists every timer
kept in Redis (each key ends by itself), shown with live counts.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app import models
from app.core.http_errors import bad_request
from app.integrations import scheduler_state
from app.modules.ops.repositories import scheduler_repo as repo

logger = logging.getLogger(__name__)

BD_OFFSET = timedelta(hours=6)            # Bangladesh time, no daylight saving
STALE_AFTER = timedelta(hours=2)
DB_WRITE_EVERY = timedelta(hours=6)
ORDER_EXPORT = "order_export"
NEXT_EXPORT_CACHE = "order_export_next_ts"
STALE_QUEUE_JOB_SECONDS = 90


def _run_order_export(db: Session, options: dict) -> dict:
    from app.modules.customers.services import order_sheet_export
    return order_sheet_export.run(db, options)


def _run_maintenance(db: Session, options: dict) -> dict:
    from app.modules.ops.services import maintenance_service
    return maintenance_service.run(db)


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
            "syncs_per_day": ("Sheet syncs each Page may run per day", 3, 1, 20, "times"),
        },
        "run": _run_order_export,
    },
    "maintenance": {
        "kind": "auto", "hourly": 13, "title": "Maintenance",
        "description": "Every hour, one job runs every cleanup step in turn: Page deletions, subscriptions, stuck "
                       "products, Bot Tester data, customer data, Test Lab logs, table retention and system logs. "
                       "A step with nothing due is skipped without touching the database.",
        "run": _run_maintenance,
    },
}

# Data deleted by itself after a time limit (no job needed), outside Redis: shown in the panel.
RETENTION = [
    {"key": "tester", "title": "Bot Tester data", "rule": "24 hours", "detail": "Test customers' sessions and orders."},
    {"key": "system_logs", "title": "System logs", "rule": "12 hours", "detail": "Kept within the disk budget."},
    {"key": "errors", "title": "Grouped errors", "rule": "7 days", "detail": "System Monitor → Errors."},
    {"key": "token_audit", "title": "Token audit log", "rule": "30 days", "detail": "Who used which access token."},
]

# Every timer kept in Redis (each key ends by itself): group, title, which Redis ("chat" = the memory-only one),
# the key pattern, when it ends, what it is for. The panel shows the live key count and the soonest end.
_DAY = "24 h after the last message"
REDIS_TIMERS = [
    ("Customers", "inbox", "Messages screen", "chat", "inbox:v1:*:h", _DAY,
     "Customer, bot and your messages, the customer's name and the Stop replies hold. A new message from "
     "the customer starts the 24 hours again."),
    ("Customers", "bot_memory", "Bot memory", "chat", "chat:v1:*", _DAY,
     "What the bot remembers of the conversation, so it can follow up. A new message starts the 24 hours again."),
    ("Customers", "stop_replies", "Stop replies", "chat", None, "10 min after your message",
     "The bot stays quiet while you are writing to a customer (kept with the Messages screen)."),
    ("Customers", "slow_replies", "Slow replies", "main", "nuronixis:behavior:v2:slow:*", _DAY,
     "A noisy customer's step: replies come 15 min later, then ×3 each step. Each message renews it."),
    ("Customers", "noise", "Noise counter", "main", "nuronixis:behavior:v2:burst:*", "2 minutes",
     "More than 10 messages within 2 minutes is one noise point (5 points = one Slow replies step)."),
    ("Replies", "combine", "Message combining", "main", "nuronixis:combine:pending:*",
     "Seconds after the last message",
     "Rapid messages wait together and get one reply (later with Slow replies). Count = customers waiting."),
    ("Replies", "queued", "Replies waiting for their time", "queue", None, "At their time",
     "Combined and slow replies and retries waiting in the worker queue."),
    ("Replies", "conv_lock", "One reply at a time", "main", "nuronixis:conv-lock:*", "1 minute at most",
     "A customer's messages are answered one after another, never at the same time."),
    ("Replies", "dedup", "Duplicate guard", "main", "webhook:mid:*", "24 hours",
     "A message Facebook sends twice is answered once."),
    ("Replies", "speed_limit", "Message speed limit", "main", "webhook:freq:*", "1 minute",
     "More than 10 messages a minute from one customer are dropped before any AI cost."),
    ("Replies", "page_busy", "Page busy counter", "main", "nuronixis:page-busy:*", "3 hours",
     "How many replies a Page has in work; a safety limit in case a count is ever missed."),
    ("Costs", "ai_cost", "AI cost per Page", "main", "nuronixis:behavior:v2:spent:*", "2 days",
     "Today's AI spend per Page, for the daily cap."),
    ("Costs", "tester_cost", "Bot Tester cost", "main", "nuronixis:tester:cost:*", "2 days",
     "Today's Bot Tester AI spend, for its daily cap."),
    ("Costs", "openai_limit", "OpenAI speed limit", "main", "rl:*", "1 minute",
     "Calls to OpenAI per minute stay under the account limit."),
    ("Caches", "search", "Search and understanding", "main", "nuronixis:search:e[0-9]*", "10 minutes",
     "The same question is not paid for twice; a product change clears it at once."),
    ("Caches", "cart", "Cart", "main", "nuronixis:wishlist:v1:*", "30 minutes", "The customer's cart, kept fast."),
    ("Caches", "order_lookup", "Order lookup", "main", "nuronixis:order_lookup:v1:*", "5 minutes",
     "An order code's answer."),
    ("Caches", "subscription", "Subscription check", "main", "nuronixis:sub_gate:v1:*", "5 minutes",
     "Whether a Page's plan lets the bot answer."),
    ("Caches", "top_selling", "Top sellers", "main", "nuronixis:top_selling:v1:*", "1 hour",
     "Each Page's best-selling products."),
    ("Sign-in", "revoked", "Signed-out logins", "main", "nuronixis:auth:revoked:*",
     "Until the login's end", "A signed-out login can never be used again."),
    ("Sign-in", "sse", "Live update tickets", "main", "nuronixis:sse-ticket:*", "1 minute",
     "One-time tickets for the live panels."),
    ("Sign-in", "meta_connect", "Facebook connect", "main", "meta_oauth_*", "10 minutes",
     "A Page connection that was started but not finished."),
    ("Sign-in", "google_connect", "Google connect", "main", "google_oauth_state:*", "10 minutes",
     "A Google Sheet connection that was started but not finished."),
    ("Worker", "heartbeat", "Worker heartbeat", "main", "nuronixis:worker:[hm]*",
     "Every 30 seconds", "Shows the worker is alive; gone 10 minutes after the worker stops."),
    ("Worker", "running", "Running jobs list", "main", "nuronixis:worker:running", "6 hours",
     "Which jobs run now (System Monitor); a safety limit."),
    ("Worker", "job_results", "Job results", "main", "arq:result:*", "1 hour", "Finished jobs' results."),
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


def _epoch(dt: datetime) -> float:
    return dt.replace(tzinfo=timezone.utc).timestamp()


def _remember_next(key: str, when: datetime | None) -> None:
    """A daily job's next run changed: keep it in Redis (the queue job and Maintenance read it there)."""
    if key != ORDER_EXPORT or when is None:
        return
    ts = _epoch(when)
    scheduler_state.cache_set(NEXT_EXPORT_CACHE, str(ts), 8 * 24 * 3600)
    scheduler_state.set_due(scheduler_state.ORDER_EXPORT, ts)


def _load_next_ts() -> float:
    """The export's next run: from Redis, or from Postgres (then remembered)."""
    cached = scheduler_state.cache_get(NEXT_EXPORT_CACHE)
    if cached is not None:
        try:
            return float(cached)
        except ValueError:
            pass
    from app.core.database import SessionLocal
    db = SessionLocal()
    try:
        row = _row(db, ORDER_EXPORT)
        _remember_next(ORDER_EXPORT, row.next_run_at)
        return _epoch(row.next_run_at)
    finally:
        db.close()


def next_export_at(db: Session) -> datetime | None:
    """The export's next run (Postgres). For Maintenance's step and the panel."""
    return _row(db, ORDER_EXPORT).next_run_at


async def ensure_scheduled(pool) -> None:
    """Queue the order export for its next run. The job id holds the time, so asking again for the same time
    queues nothing, and an older time (the admin changed it) is recognised as stale when it fires."""
    import asyncio
    ts = await asyncio.to_thread(_load_next_ts)
    await pool.enqueue_job("scheduled_run_task", ORDER_EXPORT, ts, _job_id=f"sched:{ORDER_EXPORT}:{int(ts)}",
                           _defer_until=datetime.fromtimestamp(ts, tz=timezone.utc))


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
        _remember_next(key, nxt)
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
    last = scheduler_state.get_last(row.key)            # the live last run (Redis); Postgres is the fallback
    since = scheduler_state.running_since(row.key)
    out = {"key": row.key, "kind": job["kind"], "title": job["title"], "description": job["description"],
           "schedule": schedule_text(job), "editable": not auto,
           "daily_time": None if auto else row.daily_time, "timezone": "Bangladesh time (UTC+6)",
           "options": [{"name": n, "label": s[0], "value": values[n], "min": s[2], "max": s[3], "unit": s[4]}
                       for n, s in job.get("options", {}).items()],
           "next_run_at": iso(next_at), "running": since is not None,
           "running_since": iso(datetime.utcfromtimestamp(since)) if since else None,
           "last_run_at": last["last_run_at"] if last else iso(row.last_run_at),
           "last_status": last["last_status"] if last else row.last_status,
           "last_summary": (last["last_summary"] if last else row.last_summary) or {}}
    if row.key == "maintenance":
        from app.modules.ops.services import maintenance_service
        out["steps"] = maintenance_service.steps_overview()
    return out


def list_jobs(db: Session) -> list[dict]:
    return [serialize(_row(db, key)) for key in JOBS]


def _iso_ts(ts: float | None) -> str | None:
    return datetime.utcfromtimestamp(ts).isoformat() + "Z" if ts else None


def retention() -> list[dict]:
    return [dict(item) for item in RETENTION]


def redis_timers() -> list[dict]:
    """Every Redis timer with its live key count and soonest end; the Messages screen also gets the number of
    conversations kept now and when the next one disappears."""
    from app.integrations import live_inbox, redis_timers as live
    groups: dict[str, list[str]] = {}
    for _g, _k, _t, store, pattern, _r, _d in REDIS_TIMERS:
        if pattern and store in ("main", "chat"):
            groups.setdefault(store, []).append(pattern)
    stats = live.snapshot(groups)
    queued = live.delayed_jobs()
    inbox = live_inbox.conversations_summary()
    out = []
    for group, key, title, store, pattern, rule, detail in REDIS_TIMERS:
        st = queued if store == "queue" else stats.get(pattern) or {}
        row = {"group": group, "key": key, "title": title, "rule": rule, "detail": detail,
               "redis": "Chat memory" if store == "chat" else "Main",
               "keys": st.get("keys"), "capped": st.get("capped", False), "next_end_at": _iso_ts(st.get("next_end"))}
        if key == "inbox":
            row["conversations"] = inbox["conversations"]
            row["next_end_at"] = _iso_ts(inbox["next_expiry"])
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
        _remember_next(key, row.next_run_at)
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
    """Run the job now unless it is already running. scheduled=True also moves a daily job's next run to tomorrow.
    Returns {"key", "status", "summary"}, or None when another run holds the lock."""
    if key not in JOBS:
        raise bad_request("Unknown scheduled job.", 404)
    job = JOBS[key]
    token = scheduler_state.acquire(key, int(STALE_AFTER.total_seconds()))
    if token is None:
        logger.info("[SCHEDULER] %s already running", key)
        return None
    try:
        daily = job["kind"] == "daily"
        if daily and scheduled:
            row = _row(db, key)
            row.next_run_at = next_run_after(row.daily_time, datetime.utcnow())
            db.commit()
            _remember_next(key, row.next_run_at)
        status, summary = "ok", {}
        try:
            summary = job["run"](db, options(db, key) if job.get("options") else {}) or {}
            if summary.get("failed_pages") or summary.get("customers_error") or summary.get("failed_steps"):
                status = "partial"
        except Exception as exc:  # noqa: BLE001 — a failed run is shown in the panel; the next run tries again
            db.rollback()
            logger.exception("[SCHEDULER] %s failed", key)
            status, summary = "failed", {"error": f"{type(exc).__name__}: {exc}"[:300]}
        finished = datetime.utcnow()
        scheduler_state.save_last(key, {"last_run_at": finished.isoformat() + "Z", "last_status": status,
                                        "last_summary": summary})
        # Postgres keeps the last run too, but a quiet successful automatic run is written only now and then.
        if daily or status != "ok" or scheduler_state.db_write_due(key, int(DB_WRITE_EVERY.total_seconds())):
            row = _row(db, key)
            row.running_since, row.last_run_at, row.last_status, row.last_summary = None, finished, status, summary
            db.commit()
        logger.info("[SCHEDULER] %s finished: %s", key, status)
        return {"key": key, "status": status, "summary": summary}
    finally:
        scheduler_state.release(key, token)


# ── ARQ entry points ────────────────────────────────────────────────────────────────

def _with_db(fn, *args):
    from app.core.database import SessionLocal
    db = SessionLocal()
    try:
        return fn(db, *args)
    finally:
        db.close()


async def scheduled_run_task(ctx: dict, key: str, due_ts: float) -> dict:
    """The one-time queue job of a daily job, set for its exact time. Runs it, then queues the next one."""
    import asyncio
    current = await asyncio.to_thread(_load_next_ts) if key == ORDER_EXPORT else due_ts
    if abs(current - due_ts) > STALE_QUEUE_JOB_SECONDS:
        return {"stale": True}                 # the admin changed the time after this job was queued
    await asyncio.to_thread(_with_db, run, key, True)
    if key == ORDER_EXPORT:
        await ensure_scheduled(ctx["redis"])
    return {"ran": True}


EXACT_CHECK_SECONDS = 30


async def dispatch_exact(pool, now_ts: float | None = None) -> bool:
    """Start the exact-time steps if one is due. One Redis read when nothing is due; the job id holds the 30-second
    window, so two workers asking in the same window start one run."""
    import asyncio
    import time
    now_ts = time.time() if now_ts is None else now_ts
    if not await asyncio.to_thread(scheduler_state.exact_due, now_ts):
        return False
    await pool.enqueue_job("exact_steps_task", _job_id=f"exact:{int(now_ts // EXACT_CHECK_SECONDS)}")
    return True


GUARD_EVERY_SECONDS = 600           # an early log cleanup at most every 10 minutes
GUARD_FOLDER_CHECK_EVERY = 10       # the log folder size is looked at every 10th check (5 minutes)


async def check_guards(pool, tick: int) -> str | None:
    """Threshold trigger: free disk below the guard, or the system logs over their budget, starts the log cleanup
    now instead of at the next hour. No database; debounced so a cleanup that cannot free enough does not loop."""
    import asyncio
    from app.modules.ops.services import log_maintenance
    reason = await asyncio.to_thread(log_maintenance.guard_reason, tick % GUARD_FOLDER_CHECK_EVERY == 0)
    if reason is None or not scheduler_state.claim_once("logs-guard", GUARD_EVERY_SECONDS):
        return None
    await pool.enqueue_job("logs_guard_task", reason)
    return reason


async def logs_guard_task(ctx: dict, reason: str) -> dict:
    """The early log cleanup. Files only; its result is kept in Redis for the panel."""
    import asyncio
    from app.modules.ops.services import log_maintenance
    out = await asyncio.to_thread(_with_db, log_maintenance.run_files)
    summary = {"reason": reason, "freed_bytes": out.get("freed_bytes", 0), "warnings": out.get("warnings") or []}
    scheduler_state.save_last("logs_guard", {"last_run_at": datetime.utcnow().isoformat() + "Z", **summary})
    logger.warning("[SCHEDULER] early log cleanup (%s): freed %s bytes", reason, summary["freed_bytes"])
    return summary


async def exact_steps_task(ctx: dict) -> dict:
    """Runs Page deletions and subscription changes at the moment they are due."""
    import asyncio

    def go(db):
        from app.modules.ops.services import maintenance_service
        token = scheduler_state.acquire("maintenance-exact", int(STALE_AFTER.total_seconds()))
        if token is None:
            return {"skipped": "already running"}
        try:
            return maintenance_service.run_exact(db)
        finally:
            scheduler_state.release("maintenance-exact", token)
    return await asyncio.to_thread(_with_db, go)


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
