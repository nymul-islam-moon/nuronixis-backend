#!/usr/bin/env python3
"""Nuronixis host helper (N50) — runs on the SERVER (not in Docker), from the
server user's crontab, once a minute. Installed by install_host_agent.sh.

It is the only part of the System Monitor that touches Docker, and it only:
  1. writes a read-only snapshot to logs/ops/host_status.json
     (docker system df, container states + restart counts, git commits);
  2. when the app has written logs/ops/cleanup_request.json, runs this FIXED
     list and nothing else:
        docker builder prune -f      (unused build cache)
        docker image prune -f        (dangling images only)
     and writes the result to cleanup_result.json / cleanup_history.jsonl.

It never stops/starts/removes containers, never touches volumes (database,
Redis), media or .env, and never executes anything from the request file —
only the request id is read.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[2]
FRONTEND_DIR = Path(os.environ.get("NURONIXIS_FRONTEND_DIR", APP_DIR.parent / "nuronixis-frontend"))
OPS = APP_DIR / "logs" / "ops"
PROJECT_PREFIX = "nuronixis"
_ID = re.compile(r"^[0-9a-f]{32}$")
_UNITS = {"B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12, "kB": 1e3}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _run(args: list[str], timeout: int = 60) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)


def _size(text: str) -> int:
    """'2.686GB' / '75.71MB' / '0B' -> bytes."""
    m = re.match(r"^\s*([\d.]+)\s*([kKMGT]?B)", text or "")
    if not m:
        return 0
    return int(float(m.group(1)) * _UNITS.get(m.group(2), _UNITS.get(m.group(2).upper(), 1)))


def _write_json(name: str, data: dict) -> None:
    path = OPS / name
    tmp = path.with_suffix(".tmp-agent")
    tmp.write_text(json.dumps(data))
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def docker_df() -> dict:
    code, out = _run(["docker", "system", "df", "--format", "{{json .}}"])
    keys = {"Images": "images", "Containers": "containers", "Local Volumes": "volumes", "Build Cache": "build_cache"}
    result = {}
    if code != 0:
        return {"error": out[-300:]}
    for line in out.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        key = keys.get(row.get("Type"))
        if key:
            result[key] = {
                "count": int(row.get("TotalCount") or 0),
                "active": int(row.get("Active") or 0),
                "size_bytes": _size(row.get("Size", "")),
                "reclaimable_bytes": _size(row.get("Reclaimable", "")),
            }
    return result


def containers() -> list[dict]:
    code, out = _run(["docker", "ps", "-a", "--format", "{{json .}}"])
    if code != 0:
        return []
    rows = []
    for line in out.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        name = row.get("Names", "")
        if not name.startswith(PROJECT_PREFIX):
            continue
        rows.append({"name": name, "state": row.get("State"), "status": row.get("Status"),
                     "image": row.get("Image"), "restarts": None})
    if rows:
        code, out = _run(["docker", "inspect", "--format", "{{.Name}} {{.RestartCount}} {{.State.StartedAt}}",
                          *[r["name"] for r in rows]])
        if code == 0:
            info = {}
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 3:
                    info[parts[0].lstrip("/")] = (int(parts[1]), parts[2])
            for r in rows:
                if r["name"] in info:
                    r["restarts"], r["started_at"] = info[r["name"]]
    return rows


def commit(repo: Path) -> dict | None:
    if not (repo / ".git").exists():
        return None
    code, out = _run(["git", "-C", str(repo), "log", "-1", "--format=%h|%cI|%s"])
    if code != 0:
        return None
    sha, when, subject = (out.split("|", 2) + ["", ""])[:3]
    _c, branch = _run(["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"])
    return {"commit": sha, "date": when, "subject": subject[:120], "branch": branch}


def write_status() -> None:
    du = shutil.disk_usage(APP_DIR)
    _write_json("host_status.json", {
        "generated_at": _now(),
        "docker_df": docker_df(),
        "containers": containers(),
        "commits": {"backend": commit(APP_DIR), "frontend": commit(FRONTEND_DIR)},
        "disk": {"total": du.total, "used": du.used, "free": du.free},
    })


def handle_cleanup() -> None:
    try:
        request = json.loads((OPS / "cleanup_request.json").read_text())
    except (OSError, ValueError):
        return
    req_id = str(request.get("id", ""))
    if not _ID.match(req_id):
        return
    try:
        last = json.loads((OPS / "cleanup_result.json").read_text())
        if last.get("id") == req_id:
            return            # already done
    except (OSError, ValueError):
        pass

    started = _now()
    free_before = shutil.disk_usage(APP_DIR).free
    steps = []
    ok = True
    for label, args in (("build cache", ["docker", "builder", "prune", "-f"]),
                        ("dangling images", ["docker", "image", "prune", "-f"])):
        code, out = _run(args, timeout=900)
        ok = ok and code == 0
        steps.append({"step": label, "ok": code == 0, "output": out[-400:]})
    free_after = shutil.disk_usage(APP_DIR).free
    result = {"id": req_id, "requested_at": request.get("requested_at"), "started_at": started,
              "finished_at": _now(), "ok": ok, "freed_bytes": max(0, free_after - free_before), "steps": steps}
    _write_json("cleanup_result.json", result)
    history = OPS / "cleanup_history.jsonl"
    lines = history.read_text().splitlines()[-19:] if history.exists() else []
    lines.append(json.dumps({k: result[k] for k in ("id", "finished_at", "ok", "freed_bytes")}))
    tmp = history.with_suffix(".tmp-agent")
    tmp.write_text("\n".join(lines) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, history)


def main() -> int:
    if not OPS.is_dir():
        print(f"{OPS} does not exist yet — start the backend once first.", file=sys.stderr)
        return 1
    with open(OPS / ".agent.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0      # previous run (e.g. a long prune) still going
        handle_cleanup()
        write_status()
    return 0


if __name__ == "__main__":
    sys.exit(main())
