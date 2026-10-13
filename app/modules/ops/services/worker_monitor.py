"""Live worker monitor (N55): is the worker alive, how many slots are busy,
what is running, how long the queue waits.

Sources (all Redis, written by the worker or by ARQ itself):
  - heartbeat + max_jobs   -> alive / stale / down and the real slot count
  - arq:in-progress:*      -> jobs running right now (ARQ's own bookkeeping)
  - running-job registry   -> WHICH job, from the worker's on_job_start hook
  - arq:queue (sorted set) -> jobs waiting, score = when they became due
No customer details are exposed: only job type, page name and timings.
"""
from __future__ import annotations

import json
import time
import uuid

from sqlalchemy.orm import Session

from app.core.settings import settings
from app.integrations import arq_queue
from app.modules.pages.services import page_service

WORKER_STALE_SECONDS = 90


def _text(value) -> str:
    return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)


def _label(function: str) -> str:
    return arq_queue.JOB_LABELS.get(function) or function.replace("_task", "").replace("_", " ").capitalize()


def _page_name(db: Session, ref) -> str | None:
    if not ref or len(ref) != 2:
        return None
    kind, value = ref
    try:
        if kind == "meta":
            page = page_service.get_page_by_meta_id(db, value)
        else:
            page = page_service.get_page(db, uuid.UUID(value))
    except Exception:  # noqa: BLE001 — a bad id must not break the monitor
        db.rollback()
        return None
    return (page.page_name or page.page_username) if page else None


async def snapshot(db: Session) -> dict:
    pool = await arq_queue.get_arq_pool()
    age = await arq_queue.worker_heartbeat_age()
    if age is None:
        state = "down"
    elif age > WORKER_STALE_SECONDS:
        state = "stale"
    else:
        state = "ok"

    raw_max = await pool.get(arq_queue.MAX_JOBS_KEY)
    try:
        total = int(raw_max) if raw_max is not None else None
    except (TypeError, ValueError):
        total = None
    if total is None and settings.server_configured:
        total = settings.total_workers

    in_progress: set[str] = set()
    async for key in pool.scan_iter(match="arq:in-progress:*", count=200):
        in_progress.add(_text(key).rsplit(":", 1)[-1])

    registry = {_text(k): v for k, v in (await pool.hgetall(arq_queue.RUNNING_KEY)).items()}
    gone = [job_id for job_id in registry if job_id not in in_progress]
    if gone:
        await pool.hdel(arq_queue.RUNNING_KEY, *gone)        # crashed / finished without the hook

    running = []
    now = time.time()
    # A dead worker runs nothing, even if ARQ's in-progress keys are still
    # there (they outlive a crash by up to the job timeout).
    if state != "down":
        for job_id, raw in registry.items():
            if job_id not in in_progress:
                continue
            try:
                entry = json.loads(_text(raw))
            except ValueError:
                continue
            running.append({
                "job_id": job_id[:8],
                "type": _label(entry.get("function") or "unknown"),
                "page": _page_name(db, entry.get("ref")),
                "running_seconds": max(0, int(now - float(entry.get("started") or now))),
                "attempt": entry.get("attempt"),
            })
    running.sort(key=lambda r: -r["running_seconds"])

    busy = len(in_progress) if state != "down" else 0
    if total is not None:
        busy = min(busy, total)

    # ARQ keeps a job in the queue until it FINISHES, so running jobs are in
    # there too: they are not "waiting". With a dead worker nothing is running.
    running_ids = in_progress if state != "down" else set()
    waiting = max(0, int(await pool.zcard(arq_queue.DEFAULT_QUEUE_NAME)) - len(running_ids))
    oldest_wait = 0
    if waiting:
        window = await pool.zrange(arq_queue.DEFAULT_QUEUE_NAME, 0, len(running_ids) + 50, withscores=True)
        for member, score in window:
            if _text(member) in running_ids:
                continue
            oldest_wait = max(0, int(now - score / 1000))        # score = due time in ms
            break

    return {
        "worker": {"state": state, "heartbeat_age_seconds": round(age) if age is not None else None},
        "slots": {"total": total, "busy": busy, "free": max(0, total - busy) if total is not None else None},
        "queue": {"waiting": waiting, "oldest_wait_seconds": oldest_wait},
        "running": running,
        "generated_at": now,
    }
