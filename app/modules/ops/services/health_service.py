"""Health, metrics, storage and the one-call report of the System Monitor
(N50). Everything is read-only and works without Docker access: services
are checked over the internal network, the host is read from /proc and the
mounted filesystem, Docker details come from the host helper's snapshot.

Status per component: "ok" (green), "warn" (yellow), "down" (red).
"""
from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from sqlalchemy.orm import Session

from app.core import log_portal
from app.core.settings import settings
from app.integrations import arq_queue
from app.modules.ops.repositories import ops_repo
from app.modules.ops.services import error_tracker, host_bridge, log_maintenance, log_reader, worker_monitor

_APP_ROOT = Path(__file__).resolve().parents[4]
_PROCESS_STARTED = time.time()
NGINX_URL = os.getenv("OPS_NGINX_URL", "http://nginx:80/")
FRONTEND_URL = os.getenv("OPS_FRONTEND_URL", "http://frontend:80/")
WORKER_STALE_SECONDS = 90


def _component(name: str, status: str, detail: str, **extra) -> dict:
    return {"name": name, "status": status, "detail": detail, **extra}


def _worst(statuses: list[str]) -> str:
    if "down" in statuses:
        return "down"
    if "warn" in statuses:
        return "warn"
    return "ok"


# ── Host (from /proc — the container shares the host kernel) ──────────────

def memory() -> dict:
    info = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, rest = line.partition(":")
            info[key] = int(rest.strip().split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        return {}
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", 0)
    return {
        "total": total, "available": avail, "used": total - avail,
        "available_pct": round(avail * 100 / total, 1) if total else 0.0,
        "swap_total": info.get("SwapTotal", 0), "swap_free": info.get("SwapFree", 0),
    }


def cpu() -> dict:
    cores = os.cpu_count() or 1
    try:
        l1, l5, l15 = os.getloadavg()
    except OSError:
        l1 = l5 = l15 = 0.0
    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        uptime = None
    return {"cores": cores, "load_1m": round(l1, 2), "load_5m": round(l5, 2), "load_15m": round(l15, 2),
            "load_per_core": round(l5 / cores, 2), "host_uptime_seconds": uptime}


def backend_commit() -> dict | None:
    git = _APP_ROOT / ".git"
    try:
        head = (git / "HEAD").read_text().strip()
        if head.startswith("ref: "):
            ref = head[5:]
            ref_file = git / ref
            if ref_file.exists():
                sha = ref_file.read_text().strip()
            else:
                sha = next((ln.split()[0] for ln in (git / "packed-refs").read_text().splitlines()
                            if ln.endswith(" " + ref)), "")
            return {"branch": ref.rsplit("/", 1)[-1], "commit": sha[:7]}
        return {"branch": None, "commit": head[:7]}
    except (OSError, StopIteration):
        return None


# ── Checks ─────────────────────────────────────────────────────────────────

async def _http_check(name: str, url: str) -> dict:
    start = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=3.0, follow_redirects=False) as client:
            r = await client.get(url)
        ms = round((time.perf_counter() - start) * 1000)
        if r.status_code >= 500:
            return _component(name, "down", f"HTTP {r.status_code}", response_ms=ms)
        return _component(name, "ok", f"HTTP {r.status_code} in {ms} ms", response_ms=ms)
    except Exception as exc:  # noqa: BLE001
        return _component(name, "down", f"not reachable ({type(exc).__name__})")


async def _redis_and_worker() -> list[dict]:
    out = []
    try:
        stats = await arq_queue.redis_stats()
        out.append(_component("redis", "ok", f"{stats['used_memory_bytes'] / 1048576:.1f} MB used", **stats))
    except Exception as exc:  # noqa: BLE001
        out.append(_component("redis", "down", f"not reachable ({type(exc).__name__})"))
        out.append(_component("worker", "down", "unknown — Redis is down"))
        out.append(_component("queue", "down", "unknown — Redis is down"))
        return out

    age = await arq_queue.worker_heartbeat_age()
    if age is None:
        out.append(_component("worker", "down", "no heartbeat — worker is not running"))
    elif age > WORKER_STALE_SECONDS:
        out.append(_component("worker", "down", f"last heartbeat {int(age)} s ago — worker down or hung",
                              heartbeat_age_seconds=round(age)))
    else:
        out.append(_component("worker", "ok", f"alive (heartbeat {int(age)} s ago)",
                              heartbeat_age_seconds=round(age)))

    depth = await arq_queue.queue_depth()
    busy = await arq_queue.count_busy_workers()
    total = settings.total_workers if settings.server_configured else None
    status = "warn" if depth >= 50 else "ok"
    out.append(_component("queue", status, f"{depth} waiting, {busy} running",
                          waiting=depth, running=busy, total_workers=total))
    return out


def _db_check(db: Session) -> dict:
    start = time.perf_counter()
    try:
        ops_repo.ping(db)
        size = ops_repo.database_size_bytes(db)
        ms = round((time.perf_counter() - start) * 1000)
        return _component("database", "ok", f"{size / 1048576:.0f} MB, {ms} ms", size_bytes=size, response_ms=ms)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        return _component("database", "down", f"not reachable ({type(exc).__name__})")


def _disk_check() -> dict:
    d = log_maintenance.disk_usage()
    status = "down" if d["free_pct"] < 10 else ("warn" if d["free_pct"] < 20 else "ok")
    return _component("disk", status, f"{d['free'] / 1073741824:.1f} GB free ({d['free_pct']}%)", **d)


def _memory_check() -> dict:
    m = memory()
    if not m:
        return _component("memory", "warn", "unknown")
    status = "down" if m["available_pct"] < 10 else ("warn" if m["available_pct"] < 20 else "ok")
    detail = f"{m['available'] / 1073741824:.1f} GB available ({m['available_pct']}%)"
    if not m["swap_total"]:
        detail += ", no swap"
    return _component("memory", status, detail, **m)


def _cpu_check() -> dict:
    c = cpu()
    status = "down" if c["load_per_core"] > 1.5 else ("warn" if c["load_per_core"] > 1.0 else "ok")
    return _component("cpu", status, f"load {c['load_1m']} / {c['load_5m']} / {c['load_15m']} on {c['cores']} cores", **c)


def _containers_check() -> dict:
    host = host_bridge.host_status()
    if host["agent"] == "not_installed":
        return _component("containers", "warn", "host helper not installed — container status unknown")
    if host["agent"] == "stale":
        return _component("containers", "warn", f"host helper last reported {host['age_seconds']} s ago")
    containers = (host["data"] or {}).get("containers") or []
    not_running = [c["name"] for c in containers if c.get("state") != "running"]
    if not_running:
        return _component("containers", "down", "not running: " + ", ".join(not_running), containers=containers)
    return _component("containers", "ok", f"{len(containers)} running", containers=containers)


async def health(db: Session) -> dict:
    nginx, frontend, rw = await asyncio.gather(
        _http_check("nginx", NGINX_URL), _http_check("frontend", FRONTEND_URL), _redis_and_worker(),
    )
    # Blocking checks (database, disk, /proc, host file) run in a thread so they never stall the event loop.
    db_c, disk_c, mem_c, cpu_c, cont_c = await asyncio.gather(
        asyncio.to_thread(_db_check, db), asyncio.to_thread(_disk_check), asyncio.to_thread(_memory_check),
        asyncio.to_thread(_cpu_check), asyncio.to_thread(_containers_check),
    )
    components = [
        _component("api", "ok", f"up {int(time.time() - _PROCESS_STARTED)} s"),
        db_c, *rw, nginx, frontend, disk_c, mem_c, cpu_c, cont_c,
    ]
    return {"status": _worst([c["status"] for c in components]), "components": components}


def metrics() -> dict:
    return {
        "cpu": cpu(),
        "memory": memory(),
        "disk": log_maintenance.disk_usage(),
        "api_15m": log_reader.access_stats(15),
        "api_60m": log_reader.access_stats(60),
    }


def version() -> dict:
    host = host_bridge.host_status()
    commits = ((host.get("data") or {}).get("commits")) or {}
    return {"backend": backend_commit(), "host_commits": commits or None}


def storage(db: Session) -> dict:
    disk = log_maintenance.disk_usage()
    b = log_maintenance.budget(db)
    try:
        db_size = ops_repo.database_size_bytes(db)
    except Exception:  # noqa: BLE001
        db.rollback()
        db_size = None
    host = host_bridge.host_status()
    docker = ((host.get("data") or {}).get("docker_df")) or None
    reclaimable = None
    if docker:
        reclaimable = sum(int(docker.get(k, {}).get("reclaimable_bytes") or 0) for k in ("build_cache", "images"))
    return {
        "disk": disk,
        "breakdown": {
            "database_bytes": db_size,
            "media_bytes": log_maintenance.dir_size(Path(settings.MEDIA_ROOT)),
            "system_logs_bytes": b["system_used_bytes"],
            "page_messages_bytes": b["pages_used_bytes"],
            "docker": docker,
        },
        "reclaimable_bytes": reclaimable,
        "budget": b,
        "maintenance": log_maintenance.last_status(),
        "host_agent": {"state": host["agent"], "age_seconds": host["age_seconds"]},
        "cleanup": host_bridge.cleanup_state(),
        "container_logs": "capped at 10 MB x 3 files per container",
    }


async def report(db: Session) -> dict:
    """Everything needed to diagnose the system in one call. File, disk and database reads run in threads."""
    recent = await asyncio.to_thread(
        ops_repo.list_errors, db, since=datetime.utcnow() - timedelta(hours=24), limit=15)
    health_v = await health(db)
    metrics_v, version_v, storage_v, problems = await asyncio.gather(
        asyncio.to_thread(metrics),
        asyncio.to_thread(version),
        asyncio.to_thread(storage, db),
        asyncio.to_thread(log_reader.read_logs, sources=list(log_portal.SOURCES), level="warning",
                          since_minutes=180, limit=100),
    )
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "health": health_v,
        "metrics": metrics_v,
        "version": version_v,
        "workers": await worker_monitor.snapshot(db),
        "storage": storage_v,
        "errors_24h": [error_tracker.to_dict(e) for e in recent],
        "recent_problems": problems,
    }
