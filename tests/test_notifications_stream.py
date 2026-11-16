"""The live notification stream: ticket gate, heartbeat, change events, limited lifetime (real local Redis)."""
import asyncio
import uuid

import pytest

from app.integrations import notify_bus
from app.modules.admin.routers import admin_notifications as router

try:
    import redis
    from app.core.settings import settings
    redis.Redis.from_url(settings.REDIS_URL, socket_timeout=1).ping()
    REDIS_OK = True
except Exception:  # noqa: BLE001
    REDIS_OK = False

needs_redis = pytest.mark.skipif(not REDIS_OK, reason="needs the local Redis")


async def _collect(n, **limits):
    out = []
    async for chunk in router._events():
        out.append(chunk)
        if len(out) >= n:
            break
    return out


@needs_redis
def test_stream_sends_heartbeat_and_a_change_event(monkeypatch):
    monkeypatch.setattr(router, "HEARTBEAT_S", 0.2)

    async def run():
        events = []

        async def reader():
            async for chunk in router._events():
                events.append(chunk)
                if 'data: {"type":"changed"}\n\n' in events:
                    return

        task = asyncio.create_task(reader())
        await asyncio.sleep(0.5)                              # connected + at least one ping by now
        await asyncio.to_thread(notify_bus.publish_changed)   # what a new notification does
        await asyncio.wait_for(task, 5)
        return events

    events = asyncio.run(run())
    assert events[0].startswith("retry:") and ": connected" in events[0]
    assert ": ping\n\n" in events
    assert 'data: {"type":"changed"}\n\n' in events


@needs_redis
def test_stream_ends_after_its_lifetime(monkeypatch):
    monkeypatch.setattr(router, "HEARTBEAT_S", 0.1)
    monkeypatch.setattr(router, "MAX_LIFETIME_S", 0.35)

    async def run():
        return [c async for c in router._events()]

    chunks = asyncio.run(asyncio.wait_for(run(), 5))
    assert chunks and chunks[0].startswith("retry:")          # it ended by itself, so the panel must reconnect


def test_stream_without_redis_ends_quietly(monkeypatch):
    async def boom():
        raise RuntimeError("redis down")
    monkeypatch.setattr(notify_bus, "subscribe", boom)

    async def run():
        return [c async for c in router._events()]

    assert asyncio.run(run()) == []


try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app import models
    from app.core import auth, secret_box
    from app.core.database import SessionLocal
    from app.integrations import stream_tickets
    with SessionLocal() as _db:
        _db.execute(models.AdminNotification.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False


@pytest.mark.skipif(not (DB_OK and REDIS_OK), reason="needs the local database and Redis")
def test_endpoints_ticket_gate(monkeypatch):
    issued = {}

    async def fake_issue(kind, subject, job_id):
        t = uuid.uuid4().hex
        issued[t] = {"kind": kind, "subject": subject, "job_id": job_id}
        return t

    async def fake_consume(ticket):
        return issued.pop(ticket, None)

    monkeypatch.setattr(stream_tickets, "issue", fake_issue)
    monkeypatch.setattr(stream_tickets, "consume", fake_consume)
    monkeypatch.setattr(router, "HEARTBEAT_S", 0.1)
    monkeypatch.setattr(router, "MAX_LIFETIME_S", 0.3)
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    sa = models.Admin(email=f"sa-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="SA", role="super_admin", is_active=True)
    mg = models.Admin(email=f"mg-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="MG", role="manager", is_active=True)
    db.add_all([sa, mg])
    db.commit()
    hdr = lambda e: {"Authorization": "Bearer " + auth.create_access_token({"email": e, "type": "admin"})}
    c = TestClient(main.app)
    try:
        assert c.post("/api/admin/notifications/stream-ticket", headers=hdr(mg.email)).status_code == 403   # managers have no bell
        assert c.post("/api/admin/notifications/stream-ticket").status_code in (401, 403)
        ticket = c.post("/api/admin/notifications/stream-ticket", headers=hdr(sa.email)).json()["data"]["ticket"]
        assert c.get("/api/admin/notifications/stream").status_code == 401                    # no ticket
        assert c.get("/api/admin/notifications/stream?ticket=nope").status_code == 401
        r = c.get(f"/api/admin/notifications/stream?ticket={ticket}")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["x-accel-buffering"] == "no" and ": connected" in r.text
        assert c.get(f"/api/admin/notifications/stream?ticket={ticket}").status_code == 401   # one use only
        other = asyncio.run(fake_issue("admin", "x", "j"))                                    # a job-stream ticket is no bell ticket
        assert c.get(f"/api/admin/notifications/stream?ticket={other}").status_code == 401
    finally:
        db.query(models.Admin).filter(models.Admin.id.in_([sa.id, mg.id])).delete(synchronize_session=False)
        db.commit()
        db.close()
