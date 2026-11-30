"""Test Lab: saved test runs, the load-test engine, the report and the one-time log file.

A run is one scenario (a conversation script) or one load test (many simulated customers) on a
test Page. Every message goes through the real Messenger pipeline in dry-run mode: nothing is sent
to Meta and no real customer is touched. Each message is recorded with its reply, latency and every
AI call (model, tokens, price). The report is computed from those records; the records themselves go
into a log file that can be downloaded once and is deleted right after, or 1 hour after the run ends.

A load run executes inside the API process. It measures the bot pipeline under load (database, Redis,
search, AI calls, order creation) but not the Meta webhook / queue hop, and it shares the server with
real traffic, so it starts gently and stops itself when the cost limit is hit or errors climb.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy.orm import Session

from app.integrations import scheduler_state

from app import models
from app.core import log_portal
from app.core.database import SessionLocal
from app.modules.bot.services import tester_service
from app.modules.ops.repositories import ops_repo, tester_run_repo
from app.shared import llm_cost_tracker

logger = logging.getLogger(__name__)

LOG_TTL = timedelta(hours=1)
MAX_CUSTOMERS = 200
MAX_CONCURRENCY = 50
MAX_RAMP_SECONDS = 120
MAX_SCRIPT_MESSAGES = 10
MAX_TOTAL_MESSAGES = 2000
DEFAULT_SCRIPT = ["hi", "{product} ache?", "{cart}", "amar cart e ki ache", "delivery charge koto?"]
FALLBACK_COST_PER_MESSAGE_USD = 0.0005     # used until a Page has a measured run
ERROR_STOP_RATE = 0.5
ERROR_STOP_MIN_MESSAGES = 20
KEEP_TRACE_CUSTOMERS = 3                   # full step trace is kept for the first few customers and for errors

_cancel_flags: set[str] = set()
_tasks: dict[str, asyncio.Task] = {}


# ── Records and report ─────────────────────────────────────────────────────

def make_record(customer: int, step: int, message: str, result: dict, latency_ms: int | None = None) -> dict:
    return {
        "customer": customer,
        "step": step,
        "message": message,
        "reply": result.get("reply"),
        "latency_ms": int(latency_ms if latency_ms is not None else (result.get("latency_ms") or 0)),
        "cost_usd": float(result.get("cost_usd") or 0.0),
        "llm_calls": list(result.get("llm_calls") or []),
        "trace": result.get("trace"),
        "error": result.get("error"),
        "at": datetime.utcnow().isoformat() + "Z",
    }


def _percentile(sorted_values: list[int], pct: float) -> int:
    if not sorted_values:
        return 0
    idx = min(len(sorted_values) - 1, max(0, int(round(pct / 100.0 * len(sorted_values) + 0.5)) - 1))
    return sorted_values[idx]


def build_summary(records: list[dict], wall_seconds: float, *, customers: int, concurrency: int,
                  planned_messages: int, stopped_reason: str | None = None) -> dict:
    n = len(records)
    latencies = sorted(r["latency_ms"] for r in records)
    errors = [r for r in records if r.get("error")]
    empty = [r for r in records if not r.get("error") and not r.get("reply")]
    total_cost = sum(r["cost_usd"] for r in records)

    by_model: dict[str, dict] = {}
    by_kind: dict[str, dict] = {}
    ai_calls = 0
    for r in records:
        for c in r["llm_calls"]:
            ai_calls += 1
            m = by_model.setdefault(c["model"], {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0})
            m["calls"] += 1
            m["prompt_tokens"] += int(c.get("prompt_tokens") or 0)
            m["completion_tokens"] += int(c.get("completion_tokens") or 0)
            m["cost_usd"] += float(c["cost_usd"])
            k = by_kind.setdefault(c["kind"], {"calls": 0, "cost_usd": 0.0})
            k["calls"] += 1
            k["cost_usd"] += float(c["cost_usd"])
    for group in (by_model, by_kind):
        for v in group.values():
            v["avg_cost_per_call_usd"] = round(v["cost_usd"] / v["calls"], 6) if v["calls"] else 0.0
            v["cost_usd"] = round(v["cost_usd"], 6)
    pricing = {m: {"input_per_1m_usd": llm_cost_tracker.PRICING[m][0], "output_per_1m_usd": llm_cost_tracker.PRICING[m][1]}
               for m in by_model if m in llm_cost_tracker.PRICING}

    error_counts: dict[str, int] = {}
    for r in errors:
        error_counts[str(r["error"])[:200]] = error_counts.get(str(r["error"])[:200], 0) + 1
    slowest = sorted(records, key=lambda r: r["latency_ms"], reverse=True)[:5]

    summary = {
        "customers": customers,
        "concurrency": concurrency,
        "messages": {"planned": planned_messages, "sent": n, "ok": n - len(errors) - len(empty),
                     "errors": len(errors), "empty_replies": len(empty)},
        "wall_seconds": round(wall_seconds, 2),
        "throughput_messages_per_second": round(n / wall_seconds, 2) if wall_seconds > 0 else 0.0,
        "latency_ms": {"avg": int(sum(latencies) / n) if n else 0, "p50": _percentile(latencies, 50),
                       "p95": _percentile(latencies, 95), "p99": _percentile(latencies, 99),
                       "max": latencies[-1] if latencies else 0},
        "cost": {"total_usd": round(total_cost, 6), "ai_calls": ai_calls,
                 "avg_per_message_usd": round(total_cost / n, 6) if n else 0.0,
                 "avg_per_customer_usd": round(total_cost / customers, 6) if customers else 0.0,
                 "by_model": by_model, "by_step": by_kind, "pricing_per_1m_tokens": pricing},
        "errors": [{"error": e, "count": c} for e, c in sorted(error_counts.items(), key=lambda t: -t[1])[:5]],
        "slowest": [{"message": r["message"][:80], "latency_ms": r["latency_ms"]} for r in slowest],
        "stopped_reason": stopped_reason,
    }
    summary["issues"] = find_issues(summary)
    return summary


def find_issues(summary: dict) -> list[str]:
    msgs = summary["messages"]
    out = []
    if msgs["sent"] and msgs["errors"] / msgs["sent"] > 0.05:
        out.append(f"{msgs['errors']} of {msgs['sent']} messages failed with an error.")
    if msgs["empty_replies"]:
        out.append(f"{msgs['empty_replies']} messages got no reply at all.")
    if summary["latency_ms"]["p95"] > 8000:
        out.append(f"Slow: 5% of replies took longer than {summary['latency_ms']['p95'] / 1000:.1f} s.")
    if summary["stopped_reason"]:
        out.append(f"The run stopped early: {summary['stopped_reason']}")
    return out


# ── Log file (one-time download, gone after 1 hour) ──────────────────────

def _log_path(name: str) -> Path:
    return log_portal.TESTLAB_DIR / name


def write_log(run: models.TesterRun, records: list[dict], summary: dict) -> str:
    log_portal.TESTLAB_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{run.id}.json"
    kept = []
    for r in records:
        item = dict(r)
        if r["customer"] >= KEEP_TRACE_CUSTOMERS and not r.get("error"):
            item["trace"] = None
        kept.append(item)
    payload = {"run": {"id": str(run.id), "kind": run.kind, "title": run.title, "page_id": str(run.page_id),
                       "params": run.params, "started_at": run.created_at.isoformat() + "Z"},
               "summary": summary, "messages": kept}
    _log_path(name).write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return name


def _finish(db: Session, run: models.TesterRun, records: list[dict], summary: dict, status: str) -> None:
    run.summary = summary
    run.status = status
    run.finished_at = datetime.utcnow()
    try:
        run.log_file = write_log(run, records, summary)
        run.log_expires_at = run.finished_at + LOG_TTL
        scheduler_state.mark_due_at(scheduler_state.TEST_LAB_LOGS, run.log_expires_at)
    except OSError as exc:
        logger.warning("[TESTLAB] could not write the run log: %s", exc)
    tester_run_repo.save(db)


def claim_log(db: Session, run_id: uuid.UUID) -> Path | None:
    """The log file of a run, for ONE download. The run forgets the file in the same step, so a second
    request gets nothing; the caller deletes the file once it has been sent."""
    purge_expired(db)
    run = tester_run_repo.get(db, run_id, lock=True)
    if run is None or not run.log_file:
        db.rollback()
        return None
    path = _log_path(run.log_file)
    run.log_file = None
    tester_run_repo.save(db)
    return path if path.is_file() else None


def purge_expired(db: Session, commit: bool = True) -> int:
    """Delete log files that were not downloaded within the hour (and orphans), and give up on runs whose
    process disappeared. Returns the number of files removed. commit=False leaves the commit to the caller
    (Maintenance runs it inside its shared transaction)."""
    now = datetime.utcnow()
    removed = 0
    for run in tester_run_repo.with_log_files(db):
        path = _log_path(run.log_file)
        if run.log_expires_at is None or run.log_expires_at <= now or not path.is_file():
            try:
                path.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
            run.log_file = None
    for run in tester_run_repo.stale_running(db, now):
        run.status = "failed"
        run.finished_at = now
        run.summary = run.summary or {"issues": ["The run was interrupted (the server restarted)."]}
    if commit:
        tester_run_repo.save(db)
    else:
        db.flush()                                  # the next query must see the changes above
    keep = {r.log_file for r in tester_run_repo.with_log_files(db)}
    if log_portal.TESTLAB_DIR.is_dir():
        for path in log_portal.TESTLAB_DIR.glob("*.json"):
            try:
                if path.name not in keep and now - datetime.utcfromtimestamp(path.stat().st_mtime) > LOG_TTL:
                    path.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                pass
    return removed


def run_to_dict(run: models.TesterRun) -> dict:
    now = datetime.utcnow()
    available = bool(run.log_file) and run.log_expires_at is not None and run.log_expires_at > now
    return {
        "id": str(run.id),
        "page_id": str(run.page_id),
        "kind": run.kind,
        "title": run.title,
        "status": run.status,
        "params": run.params,
        "summary": run.summary,
        "messages": run.messages,
        "created_at": run.created_at.isoformat() + "Z",
        "finished_at": run.finished_at.isoformat() + "Z" if run.finished_at else None,
        "log_available": available,
        "log_expires_at": run.log_expires_at.isoformat() + "Z" if available else None,
    }


# ── Scenario runs ──────────────────────────────────────────────────────────

def record_scenario(db: Session, page: models.Page, token_id: uuid.UUID | None, conversation_id: str,
                    turns: list[dict], planned: int, stopped: str | None, wall_seconds: float) -> models.TesterRun:
    run = tester_run_repo.add(db, models.TesterRun(
        page_id=page.id, token_id=token_id, kind="scenario", title=f"Scenario · {len(turns)} messages",
        params={"conversation_id": conversation_id, "messages": planned}))
    records = [make_record(0, i, t["message"], t, t.get("latency_ms")) for i, t in enumerate(turns)]
    summary = build_summary(records, wall_seconds, customers=1, concurrency=1, planned_messages=planned,
                            stopped_reason=stopped)
    _finish(db, run, records, summary, "stopped" if stopped else "done")
    return run


def start_scenario(db: Session, page: models.Page, token_id: uuid.UUID | None, *, messages: list[str],
                   conversation_id: str, reset: bool, spent_fn, add_fn) -> models.TesterRun:
    """Run a conversation in the background and return at once: the transcript grows in the run while it
    runs, so a dropped connection or a slow proxy loses nothing."""
    run = tester_run_repo.add(db, models.TesterRun(
        page_id=page.id, token_id=token_id, kind="scenario", title=f"Scenario · {len(messages)} messages",
        params={"conversation_id": conversation_id, "messages": len(messages)}, messages=[]))
    task = asyncio.create_task(_execute_scenario(run.id, page.id, token_id, messages, conversation_id, reset,
                                                 spent_fn, add_fn))
    _tasks[str(run.id)] = task
    task.add_done_callback(lambda _t, key=str(run.id): _tasks.pop(key, None))
    return run


async def _execute_scenario(run_id, page_id, token_id, messages, conversation_id, reset, spent_fn, add_fn) -> None:
    from sqlalchemy.orm.attributes import flag_modified  # noqa: PLC0415
    from app.modules.ops.services import token_service  # noqa: PLC0415

    records: list[dict] = []
    stopped = None
    started = time.perf_counter()
    try:
        for i, text in enumerate(messages):
            if str(run_id) in _cancel_flags:
                stopped = "stopped by the admin"
                break
            if token_id is not None:
                db = SessionLocal()
                try:
                    token_service.use_call(db, token_id)      # counts the call, never refuses it
                finally:
                    db.close()
            result = await tester_service.run_message(page_id, text, conversation_id, reset and i == 0)
            add_fn(float(result.get("cost_usd") or 0.0))
            records.append(make_record(0, i, text, result))
            db = SessionLocal()
            try:
                run = tester_run_repo.get(db, run_id)
                run.messages = [{k: r[k] for k in ("step", "message", "reply", "latency_ms", "cost_usd", "error")} for r in records]
                flag_modified(run, "messages")
                tester_run_repo.save(db)
            finally:
                db.close()
        status = "stopped" if stopped else "done"
    except Exception as exc:  # noqa: BLE001 — the run is saved as failed instead of vanishing
        logger.exception("[TESTLAB] scenario failed")
        stopped, status = f"{type(exc).__name__}: {exc}", "failed"
    finally:
        _cancel_flags.discard(str(run_id))
    summary = build_summary(records, time.perf_counter() - started, customers=1, concurrency=1,
                            planned_messages=len(messages), stopped_reason=stopped)
    db = SessionLocal()
    try:
        run = tester_run_repo.get(db, run_id)
        if run is not None:
            _finish(db, run, records, summary, status)
    finally:
        db.close()


# ── Load test ──────────────────────────────────────────────────────────────

def expand(template: str, product: str) -> str:
    return template.replace("{cart}", f"{product} (1)").replace("{product}", product)


def estimate(db: Session, page_id: uuid.UUID, customers: int, script: list[str]) -> dict:
    measured = tester_run_repo.recent_avg_cost_per_message(db, page_id)
    per_message = measured or FALLBACK_COST_PER_MESSAGE_USD
    messages = customers * len(script)
    est = messages * per_message
    return {"customers": customers, "messages": messages,
            "cost_per_message_usd": round(per_message, 6),
            "cost_basis": "measured on this Page's earlier runs" if measured else "default (no earlier run on this Page)",
            "estimated_cost_usd": round(est, 4),
            "suggested_max_cost_usd": round(max(est * 2, 0.05), 4)}


def start_load(db: Session, page: models.Page, token_id: uuid.UUID | None, *, customers: int, concurrency: int,
               ramp_seconds: int, script: list[str], max_cost_usd: float, spent_fn, add_fn) -> models.TesterRun:
    run = tester_run_repo.add(db, models.TesterRun(
        page_id=page.id, token_id=token_id, kind="load", title=f"Load · {customers} customers",
        params={"customers": customers, "concurrency": concurrency, "ramp_seconds": ramp_seconds,
                "script": script, "max_cost_usd": max_cost_usd}))
    task = asyncio.create_task(_execute_load(run.id, page.id, customers, concurrency, ramp_seconds, script,
                                             max_cost_usd, spent_fn, add_fn))
    _tasks[str(run.id)] = task
    task.add_done_callback(lambda _t, key=str(run.id): _tasks.pop(key, None))
    return run


def request_stop(run_id: uuid.UUID) -> bool:
    key = str(run_id)
    if key in _tasks:
        _cancel_flags.add(key)
        return True
    return False


def _product_names(page_id: uuid.UUID) -> list[str]:
    db = SessionLocal()
    try:
        return [p["name"] for p in ops_repo.list_sellable_products_for_tester(db, page_id, 200)
                if p.get("availability") != "out_of_stock"]
    finally:
        db.close()


def _purge_customers(page_id: uuid.UUID, conversations: list[str]) -> None:
    from app.modules.bot.services import tester_context  # noqa: PLC0415
    db = SessionLocal()
    try:
        for conv in conversations:
            tester_service.purge_psid(db, page_id, tester_context.new_psid(conv))
    finally:
        db.close()


async def _execute_load(run_id: uuid.UUID, page_id: uuid.UUID, customers: int, concurrency: int, ramp_seconds: int,
                        script: list[str], max_cost_usd: float, spent_fn, add_fn) -> None:
    records: list[dict] = []
    state = {"stop": None, "cost": 0.0}
    conversations = [f"ld{str(run_id)[:6]}-{i}" for i in range(customers)]
    started = time.perf_counter()
    try:
        products = await asyncio.to_thread(_product_names, page_id) or ["rice"]
        gap = ramp_seconds / customers if customers else 0
        gate = asyncio.Semaphore(concurrency)

        def should_stop() -> str | None:
            if str(run_id) in _cancel_flags:
                return "stopped by the admin"
            if max_cost_usd is not None and state["cost"] >= max_cost_usd:
                return f"the cost limit of ${max_cost_usd:g} was reached"
            errs = sum(1 for r in records if r.get("error"))
            if len(records) >= ERROR_STOP_MIN_MESSAGES and errs / len(records) > ERROR_STOP_RATE:
                return "more than half of the messages failed"
            return None

        async def customer(i: int) -> None:
            await asyncio.sleep(i * gap)
            async with gate:
                product = random.choice(products)
                for step, template in enumerate(script):
                    state["stop"] = state["stop"] or should_stop()
                    if state["stop"]:
                        return
                    text = expand(template, product)
                    t0 = time.perf_counter()
                    result = await tester_service.run_message(page_id, text, conversations[i], reset=step == 0)
                    records.append(make_record(i, step, text, result, int((time.perf_counter() - t0) * 1000)))
                    cost = float(result.get("cost_usd") or 0.0)
                    state["cost"] += cost
                    add_fn(cost)

        await asyncio.gather(*(customer(i) for i in range(customers)))
        wall = time.perf_counter() - started
        status = "stopped" if state["stop"] else "done"
        summary = build_summary(records, wall, customers=customers, concurrency=concurrency,
                                planned_messages=customers * len(script), stopped_reason=state["stop"])
    except Exception as exc:  # noqa: BLE001 — the run is saved as failed instead of vanishing
        logger.exception("[TESTLAB] load run failed")
        wall = time.perf_counter() - started
        status = "failed"
        summary = build_summary(records, wall, customers=customers, concurrency=concurrency,
                                planned_messages=customers * len(script), stopped_reason=f"{type(exc).__name__}: {exc}")
    finally:
        _cancel_flags.discard(str(run_id))
    await asyncio.to_thread(_purge_customers, page_id, conversations)
    db = SessionLocal()
    try:
        run = tester_run_repo.get(db, run_id)
        if run is not None:
            _finish(db, run, records, summary, status)
    finally:
        db.close()


def next_log_expiry(db: Session) -> datetime | None:
    """When the next Test Lab log file should be removed (None when there is none)."""
    return tester_run_repo.next_log_expiry(db)
