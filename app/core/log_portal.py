"""Log Portal (N50) — one place on disk for every log the system writes.

    logs/
    ├── system/{backend,worker,nginx,frontend}/YYYYMMDD-HH.jsonl   rolling window (UTC hours)
    ├── pages/{page}/{psid}/YYYY-MM-DD.jsonl                       page messages (local day)
    └── ops/                                                        host helper <-> app files

System logs are one JSON object per line in one file per UTC hour. Files are
only ever appended to (O_APPEND), never renamed, so the API process, the
worker and nginx can all write side by side without a rotation race; the
maintenance job (modules/ops/services/log_maintenance.py) deletes old hours.

Everything written here goes through `redact()` first: bearer tokens,
passwords, API keys and long digit runs (PSIDs, card-like numbers) never
reach the disk.
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import threading
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

LOGS_ROOT = Path(__file__).resolve().parents[2] / "logs"
SYSTEM_DIR = LOGS_ROOT / "system"
PAGES_DIR = LOGS_ROOT / "pages"
OPS_DIR = LOGS_ROOT / "ops"
TESTLAB_DIR = LOGS_ROOT / "testlab"     # one-time test-run logs, gone after download or 1 hour

SOURCES = ("backend", "worker", "nginx", "frontend")

# Request id for API requests, trace id ("m-…") for webhook messages in the
# worker. Every log line written while it is set carries it as "rid".
request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)

# Meta's message id (`mid`) of the customer message being handled. The page
# message log stamps it on every entry written meanwhile, so one conversation
# (the customer's message + the bot's reply) has a stable, Meta-given id.
message_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("message_id", default=None)

_MAX_MESSAGE_CHARS = 4000
_MAX_TRACE_CHARS = 12000


# ── Local day (page-message files reset at local midnight) ─────────────────

def local_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(os.getenv("TZ") or "Asia/Dhaka")
    except Exception:  # noqa: BLE001 — no tz database in the image
        return timezone(timedelta(hours=6))


def local_day(offset_days: int = 0) -> str:
    return (datetime.now(local_tz()) + timedelta(days=offset_days)).strftime("%Y-%m-%d")


def hour_key(ts: datetime | None = None) -> str:
    return (ts or datetime.now(timezone.utc)).strftime("%Y%m%d-%H")


# ── Redaction ──────────────────────────────────────────────────────────────

_REDACTIONS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[redacted]"),
    (re.compile(r"nxops_[A-Za-z0-9_-]{8,}"), "nxops_[redacted]"),
    (re.compile(r"nxcg_[A-Za-z0-9_-]{8,}"), "nxcg_[redacted]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{10,}"), "sk-[redacted]"),
    (re.compile(r"\bEAA[A-Za-z0-9]{20,}"), "EAA[redacted]"),
    (re.compile(
        r"(?i)([\"']?(?:password|passwd|secret|token|access_token|refresh_token|api_key|apikey|"
        r"authorization|app_secret|client_secret)[\"']?\s*[:=]\s*)([\"']?)[^\s\"',}&]+"),
     r"\1\2[redacted]"),
    # PSIDs (15-17 digits) and other long numbers: keep the last 4.
    (re.compile(r"\b\d{9,}(\d{4})\b"), r"…\1"),
)


def redact(text) -> str:
    s = str(text)
    for pattern, repl in _REDACTIONS:
        s = pattern.sub(repl, s)
    return s


# ── Writing ────────────────────────────────────────────────────────────────

def ensure_dirs() -> None:
    """Create the portal folders. ops/ and system/nginx/ are world-writable:
    the host helper (non-root, outside Docker) writes into ops/, and nginx
    worker processes (user `nginx`) create the hourly files in system/nginx/."""
    for d in [SYSTEM_DIR / s for s in SOURCES] + [PAGES_DIR, OPS_DIR, TESTLAB_DIR]:
        d.mkdir(parents=True, exist_ok=True)
    for d in (OPS_DIR, SYSTEM_DIR / "nginx"):
        try:
            os.chmod(d, 0o777)
        except OSError:
            pass


_write_lock = threading.Lock()


def write_system(source: str, entry: dict) -> None:
    """Append one entry to the current hour file of `source`. Never raises."""
    if source not in SOURCES:
        return
    entry.setdefault("ts", datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
    rid = request_id_var.get()
    if rid and "rid" not in entry:
        entry["rid"] = rid
    try:
        line = redact(json.dumps(entry, default=str, ensure_ascii=False)) + "\n"
        path = SYSTEM_DIR / source / f"{hour_key()}.jsonl"
        with _write_lock:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        pass


# ── Error sink (filled by the ops module: grouped error tracker) ───────────

_error_sink: Callable[[dict], None] | None = None
_in_sink = threading.local()


def set_error_sink(fn: Callable[[dict], None]) -> None:
    global _error_sink
    _error_sink = fn


def report_error(event: dict) -> None:
    """Hand an error to the tracker. Re-entrancy safe: an error raised while
    recording an error is dropped instead of looping."""
    if _error_sink is None or getattr(_in_sink, "active", False):
        return
    _in_sink.active = True
    try:
        _error_sink(event)
    except Exception:  # noqa: BLE001 — the tracker must never break logging
        pass
    finally:
        _in_sink.active = False


_PKG_ROOT = str(Path(__file__).resolve().parents[2])


def _short(filename: str) -> str:
    return filename[len(_PKG_ROOT) + 1:] if filename.startswith(_PKG_ROOT) else Path(filename).name


def _app_location(tb) -> str:
    """Deepest frame in our own code (not a library, not this logging layer)
    — the stable part of an error's fingerprint."""
    frames = traceback.extract_tb(tb) if tb else []
    for frame in reversed(frames):
        if "site-packages" in frame.filename or frame.filename.endswith("request_context.py"):
            continue
        return f"{_short(frame.filename)}:{frame.lineno} in {frame.name}"
    if frames:
        f = frames[-1]
        return f"{Path(f.filename).name}:{f.lineno} in {f.name}"
    return ""


class _PortalHandler(logging.Handler):
    def __init__(self, source: str):
        super().__init__(level=logging.INFO)
        self.source = source

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            message = str(record.msg)
        entry = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": message[:_MAX_MESSAGE_CHARS],
        }
        exc_text = None
        if record.exc_info and record.exc_info[1] is not None:
            exc_text = "".join(traceback.format_exception(*record.exc_info))[-_MAX_TRACE_CHARS:]
            entry["exc"] = exc_text
        write_system(self.source, entry)

        if record.levelno >= logging.ERROR:
            exc = record.exc_info[1] if record.exc_info else None
            report_error({
                "source": self.source,
                "error_type": type(exc).__name__ if exc else record.name,
                "message": redact(str(exc) if exc else message)[:1000],
                "location": _app_location(record.exc_info[2]) if exc else f"{_short(record.pathname)}:{record.lineno}",
                "traceback": redact(exc_text) if exc_text else None,
                "request_id": request_id_var.get(),
            })


_configured: set[str] = set()


def setup(source: str) -> None:
    """Attach the portal handler to the root logger once per process."""
    if source in _configured:
        return
    _configured.add(source)
    ensure_dirs()
    root = logging.getLogger()
    if root.level > logging.INFO or root.level == logging.NOTSET:
        root.setLevel(logging.INFO)
    root.addHandler(_PortalHandler(source))
