"""One-time tickets for job-progress SSE streams (S9).

EventSource cannot send an Authorization header, so the stream used to take
the access JWT in the query string — where it lands in proxy access logs.
The client now trades its Bearer token for a ticket that is valid for one
connection to one job, for 60 seconds.
"""
from __future__ import annotations

import json
import secrets

from app.integrations.arq_queue import get_arq_pool

_PREFIX = "nuronixis:sse-ticket:"
TICKET_TTL_SECONDS = 60


async def issue(kind: str, subject: str, job_id: str) -> str:
    ticket = secrets.token_urlsafe(32)
    pool = await get_arq_pool()
    await pool.set(
        f"{_PREFIX}{ticket}",
        json.dumps({"kind": kind, "subject": subject, "job_id": job_id}),
        ex=TICKET_TTL_SECONDS,
    )
    return ticket


async def consume(ticket: str) -> dict | None:
    """Return the ticket's claims and delete it (single use), or None."""
    if not ticket:
        return None
    pool = await get_arq_pool()
    raw = await pool.getdel(f"{_PREFIX}{ticket}")
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    return json.loads(raw)
